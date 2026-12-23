"""Talk to the CD/DVD drive: raw sector reads through Linux's SG_IO, and the drive's error settings.

The raw read is the CD command READ CD (0xBE) asking for the whole 2352-byte sector plus the drive's
294 bytes of error flags (C2). One sector per command: one of the three tested drives dropped its SATA
link on longer raw reads.
"""
import ctypes, fcntl, os, re, struct, subprocess, time

SG_IO = 0x2285
CDROMMULTISESSION = 0x5310
REC = 2646


class _SgIoHdr(ctypes.Structure):
    _fields_ = [('interface_id', ctypes.c_int), ('dxfer_direction', ctypes.c_int), ('cmd_len', ctypes.c_ubyte),
                ('mx_sb_len', ctypes.c_ubyte), ('iovec_count', ctypes.c_ushort), ('dxfer_len', ctypes.c_uint),
                ('dxferp', ctypes.c_void_p), ('cmdp', ctypes.c_void_p), ('sbp', ctypes.c_void_p),
                ('timeout', ctypes.c_uint), ('flags', ctypes.c_uint), ('pack_id', ctypes.c_int),
                ('usr_ptr', ctypes.c_void_p), ('status', ctypes.c_ubyte), ('masked_status', ctypes.c_ubyte),
                ('msg_status', ctypes.c_ubyte), ('sb_len_wr', ctypes.c_ubyte), ('host_status', ctypes.c_ushort),
                ('driver_status', ctypes.c_ushort), ('resid', ctypes.c_int), ('duration', ctypes.c_uint),
                ('info', ctypes.c_uint)]


class Drive:
    def __init__(self, dev):
        self.dev = dev
        self.fd = os.open(dev, os.O_RDONLY | os.O_NONBLOCK)

    def close(self):
        if self.fd is not None:
            os.close(self.fd); self.fd = None

    def _command(self, cdb, nbytes, timeout_ms=30000):
        """Send one command that returns nbytes of data. Returns the data, or None if the drive refused."""
        buf = ctypes.create_string_buffer(max(nbytes, 1)); sense = ctypes.create_string_buffer(32)
        c = (ctypes.c_ubyte * len(cdb))(*cdb)
        h = _SgIoHdr(interface_id=ord('S'), dxfer_direction=-3 if nbytes else -1, cmd_len=len(cdb), mx_sb_len=32,
                     dxfer_len=nbytes, dxferp=ctypes.cast(buf, ctypes.c_void_p),
                     cmdp=ctypes.cast(c, ctypes.c_void_p), sbp=ctypes.cast(sense, ctypes.c_void_p),
                     timeout=timeout_ms)
        try:
            fcntl.ioctl(self.fd, SG_IO, h)
        except OSError:
            return None
        if h.status or h.host_status or h.resid: return None
        return bytes(buf)[:nbytes]

    def raw_read(self, lba):
        """One raw read of one sector with error flags: 2646 bytes, or None when the drive returned no data."""
        return self._command([0xBE, 0, *struct.pack('>I', lba), 0, 0, 1, 0xFA, 0, 0], REC)

    def last_sector(self):
        """The disc's last sector number as the drive reports it now, or None (no disc, drive gone)."""
        d = self._command([0x25, 0, 0, 0, 0, 0, 0, 0, 0, 0], 8, 15000)
        return struct.unpack('>I', d[:4])[0] if d else None

    def name(self):
        """Maker and model, for keeping each drive's reads apart."""
        base = os.path.basename(os.path.realpath(self.dev))
        parts = []
        for f in ('vendor', 'model'):
            try:
                with open(f'/sys/block/{base}/device/{f}') as fh: parts.append(fh.read().strip())
            except OSError:
                pass
        return re.sub(r'[^A-Za-z0-9.-]+', '_', ' '.join(parts)).strip('_') or base

    # --- the drive's error settings (through sdparm; they are never saved in the drive) ---
    def get_setting(self, field):
        try:
            o = subprocess.run(['sdparm', f'--get={field}', self.dev], capture_output=True, text=True, timeout=60).stdout
        except (OSError, subprocess.TimeoutExpired):
            return None
        for line in o.splitlines():
            q = line.split()
            if len(q) >= 2 and q[0] == field and re.fullmatch(r'-?\d+', q[1]): return int(q[1])
        return None

    def set_settings(self, **fields):
        """E.g. set_settings(DCR=1, RRC=1). All fields go in ONE --set: sdparm uses only the last --set it is given."""
        arg = '--set=' + ','.join(f'{k}={v}' for k, v in fields.items())
        try:
            return subprocess.run(['sdparm', arg, self.dev], capture_output=True, timeout=60).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False


def wait_for_disc(dev, say=print, poll=10):
    """Wait until a disc can be opened; return its size in sectors.
    The kernel can keep the old disc's size after a disc change, so only an open that works counts."""
    told = False
    while True:
        try:
            fd = os.open(dev, os.O_RDONLY)
            try: size = os.lseek(fd, 0, os.SEEK_END)
            finally: os.close(fd)
            if size > 0: return size // 2048
        except FileNotFoundError:
            raise
        except OSError:
            pass
        if not told:
            say(f'Waiting for a disc in {dev} (a damaged disc can take minutes to start)...'); told = True
        time.sleep(poll)


def plain_read(dev, lba, timeout=120):
    """One ordinary read of one sector (the drive checks it itself). 2048 bytes or None."""
    try:
        r = subprocess.run(['dd', f'if={dev}', 'bs=2048', f'skip={lba}', 'count=1', 'iflag=direct', 'status=none'],
                           capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout if r.returncode == 0 and len(r.stdout) == 2048 else None


def last_session_start(dev):
    """First sector of the last session of a multi-session disc, or 0."""
    try:
        fd = os.open(dev, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return 0
    try:
        buf = bytearray(struct.pack('iBBxx', 0, 0, 1))      # ask for the answer as a sector number
        fcntl.ioctl(fd, CDROMMULTISESSION, buf)
        lba, xa, _ = struct.unpack('iBBxx', bytes(buf))
        return lba if xa and lba > 0 else 0
    except OSError:
        return 0
    finally:
        os.close(fd)


def slow_down(dev):
    """Ask for 4x: slow reads are more reliable on marginal discs. Not every drive listens."""
    try: subprocess.run(['eject', '-x', '4', dev], capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired): pass
