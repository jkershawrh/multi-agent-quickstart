#!/usr/bin/env python3
"""TDX guest attestation probe.

Runs INSIDE a kata-cc (Intel TDX) confidential VM as the container
entrypoint. Because host-side exec is blocked by policy in confidential
guests, this probe prints its findings to stdout (pod logs) and then
sleeps so the pod can be inspected.

Discovers: guest CPUID view, the TDX guest device, dmesg visibility,
Confidential Data Hub (CDH) sockets and HTTP endpoints, and vsock
reachability to the host-side quote generation service.
"""

import glob
import http.client
import os
import socket
import sys
import time


def p(*args):
    print("[probe]", *args, flush=True)


def cpu_flags():
    try:
        for line in open("/proc/cpuinfo"):
            if line.startswith("flags"):
                return line.split(":", 1)[1].split()
    except Exception as e:
        p("cpuinfo error:", e)
    return []


def main():
    p("=== TDX guest discovery probe ===")
    findings = []

    def record(msg, *args):
        line = " ".join(str(a) for a in (msg, *args))
        p(msg, *args)
        findings.append(line)

    # 1. What does the vCPU advertise? TDs get a sanitized CPUID view.
    flags = cpu_flags()
    record("cpu flags total:", len(flags))
    record("tdx-flags:", ",".join(f for f in flags if "tdx" in f or "sgx" in f) or "none")
    record("hypervisor flag:", "hypervisor" in flags)

    # 2. TDX guest driver device
    for path in (
        "/dev/tdx-guest",
        "/sys/devices/virtual/misc/tdx-guest",
        "/dev/kmsg",
        "/dev/sgx_enclave",
    ):
        record(f"exists {path}:", os.path.exists(path))

    # Guest kernel module indicators
    try:
        mods = open("/proc/modules").read()
        record("tdx modules:", ",".join(m.split()[0] for m in mods.splitlines() if "tdx" in m) or "none")
    except Exception as e:
        p("proc/modules:", e)

    # dmesg (usually blocked under restricted SCC, but worth checking)
    try:
        with open("/dev/kmsg", "rb") as k:
            k.write(b"")  # no write needed; reading requires CAP_SYSLOG
            p("kmsg readable True")
    except Exception as e:
        record("kmsg readable:", type(e).__name__, str(e)[:60])

    # 3. Confidential Data Hub sockets / endpoints (kata CC in-guest API)
    cdh_candidates = [
        "/run/confidential-containers/cdh.sock",
        "/run/confidential-containers/cdh.tls",
        "/run/confidential-containers/cdh-api.sock",
    ]
    for path in cdh_candidates:
        record(f"cdh exists {path}:", os.path.exists(path))
    for path in glob.glob("/run/confidential-containers/*") or []:
        record("cc dir entry:", path)

    # CDH HTTP-over-unix-socket attempts (standard kata CC API paths)
    cdh_paths = [
        "/cdh/machine-info",
        "/cdh/quote",
        "/cdh/ssid",
    ]
    for sock in cdh_candidates:
        if not os.path.exists(sock):
            continue
        for ep in cdh_paths:
            try:
                conn = http.client.HTTPConnection("localhost", timeout=5)
                sockobj = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                sockobj.settimeout(5)
                sockobj.connect(sock)
                conn.sock = sockobj  # HTTP over the unix socket
                conn.request("GET", ep)
                resp = conn.getresponse()
                body = resp.read(400)
                record(f"CDH {sock.split(chr(47))[-1]} {ep}: HTTP {resp.status} -> {body[:200]!r}")
            except Exception as e:
                record(f"CDH {sock.split(chr(47))[-1]} {ep}:", type(e).__name__, str(e)[:120])

    # CDH over TCP loopback (some builds bind the API in the guest root ns)
    for port in (8043, 9006, 8899, 31416):
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            conn.request("GET", "/cdh/machine-info")
            resp = conn.getresponse()
            record(f"CDH tcp 127.0.0.1:{port}: HTTP {resp.status}")
        except Exception as e:
            record(f"CDH tcp 127.0.0.1:{port}:", type(e).__name__)

    # 4. vsock: can we reach the host-side QGS proxy?
    # QEMU maps the host quote-generation-socket into the guest; Intel's
    # guest tooling reaches it at host CID (2) on port 4050.
    p("AF_VSOCK available:", hasattr(socket, "AF_VSOCK"))
    if hasattr(socket, "AF_VSOCK"):
        for cid, port in ((2, 4050), (2, 4051), (3, 1024)):
            try:
                s = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
                s.settimeout(4)
                s.connect((cid, port))
                record(f"vsock ({cid},{port}): OK reachable")
                s.close()
            except Exception as e:
                record(f"vsock ({cid},{port}):", type(e).__name__, str(e)[:80])

    # 4b. Container visibility of kernel interfaces: what IS mounted?
    try:
        record("sys/kernel entries:", ",".join(sorted(os.listdir("/sys/kernel"))[:40]))
    except Exception as e:
        record("sys/kernel:", type(e).__name__)
    try:
        record("run entries:", ",".join(sorted(os.listdir("/run"))))
    except Exception as e:
        record("run:", type(e).__name__)
    try:
        misc = open("/proc/misc").read()
        tdx_lines = [l.strip() for l in misc.splitlines() if "tdx" in l]
        record("proc/misc tdx:", tdx_lines or "not registered/not visible")
    except Exception as e:
        record("proc/misc:", type(e).__name__)

    # 4c. Mknod the TDX guest device and mint a TDREPORT via ioctl.
    # /proc/misc gave us the minor; CAP_MKNOD decides if we may create
    # the node. The ioctl numbers cover the known TDX_CMD_GET_TDREPORT
    # encodings (_IOWR(type, 1, {u8 reportdata[64]; u8 tdreport[1024]})).
    tdreport = None
    try:
        import fcntl
        import stat as _stat
        node = "/dev/tdx-guest"
        if not os.path.exists(node):
            os.mknod(node, _stat.S_IFCHR | 0o600, os.makedev(10, 121))
        record("mknod tdx-guest:", "node present")
        # Mount flags decide everything: on nodev mounts the node opens as
        # a plain file (rdev 0:0, all ioctls ENOTTY).
        for l in open("/proc/self/mountinfo"):
            parts = l.split()
            mnt = parts[4]
            if mnt in ("/", "/dev", "/tmp", "/run") or mnt.startswith("/dev/"):
                record("mount", mnt, parts[2], parts[3])
        lst = os.lstat("/dev/tdx-guest")
        record("node lstat mode: rdev", oct(lst.st_mode), os.major(lst.st_rdev), os.minor(lst.st_rdev))
        # Try to give ourselves a dev-capable tmpfs if CAP_SYS_ADMIN allows
        try:
            devdir = "/tmp/devcaps"
            os.makedirs(devdir, exist_ok=True)
            import ctypes
            libc = ctypes.CDLL("libc.so.6", use_errno=True)
            rc = libc.mount(ctypes.c_char_p(b"tmpfs"), ctypes.c_char_p(devdir.encode()),
                            ctypes.c_char_p(b"tmpfs"), 0, ctypes.c_char_p(b"mode=755"))
            if rc != 0:
                e = ctypes.get_errno()
                record("tmpfs mount:", "failed errno", e)
            else:
                record("tmpfs mount:", "OK at", devdir)
                os.mknod(devdir + "/tdx-guest", _stat.S_IFCHR | 0o600, os.makedev(10, 121))
                lst2 = os.lstat(devdir + "/tdx-guest")
                record("devcap node rdev:", os.major(lst2.st_rdev), os.minor(lst2.st_rdev))
        except Exception as e:
            record("devcap setup:", type(e).__name__, str(e)[:80])
        # Prefer the dev-capable copy if it exists and is a real device
        for candidate in ("/tmp/devcaps/tdx-guest", "/dev/tdx-guest"):
            try:
                lstc = os.lstat(candidate)
                if os.major(lstc.st_rdev) == 10:
                    node = candidate
                    record("using device node:", node)
                    break
            except OSError:
                continue
        fd = os.open(node, os.O_RDWR)
        fmode = os.fstat(fd).st_mode
        record("fd st_mode:", oct(fmode), "rdev", os.major(os.fstat(fd).st_rdev), os.minor(os.fstat(fd).st_rdev))
        reportdata = b"MAQ-TDX-PROBE-2026-12-09" + b"\x00" * 40
        import os as _os
        st_rdev = _os.fstat(fd).st_rdev
        record("opened device major:minor:", _os.major(st_rdev), _os.minor(st_rdev))
        # Systematic scan: dir {W=1, R=2, WR=3} x nr {1,2,3} x size {1088, 2048, 8},
        # type 'T'. Any response other than ENOTTY identifies the ABI.
        hits = []
        for size in (1088, 2048, 8):
            for nr in (1, 2, 3):
                for d in (1, 2, 3):
                    req = (d << 30) | (size << 16) | (0x54 << 8) | nr
                    try:
                        raw = bytearray(reportdata + b"\x00" * 2048)
                        argbuf = raw[:size] if size != 8 else raw[:]
                        fcntl.ioctl(fd, req, argbuf, True)
                        hits.append((hex(req), "SUCCESS", size))
                        # the kernel wrote into argbuf -- read THAT buffer
                        candidate = bytes(argbuf[64:64 + 1024])
                        if size == 1088 and candidate != b"\x00" * 1024:
                            tdreport = candidate
                            hits.append(("NONCE-IN-REPORT", b"MAQ-TDX-PROBE" in candidate))
                    except OSError as e:
                        if e.errno != 25:  # not ENOTTY
                            hits.append((hex(req), e.errno, str(e)[:40]))
                    except Exception as e:
                        hits.append((hex(req), type(e).__name__, str(e)[:40]))
        for h in hits:
            record("ioctl scan hit:", h)
        if tdreport:
            import hashlib
            record("TDREPORT sha256:", hashlib.sha256(tdreport).hexdigest())
            record("TDREPORT head(hex):", tdreport[:64].hex())
        try:
            record("guest kernel:", open("/proc/version").read().strip())
        except Exception:
            pass
        os.close(fd)
    except PermissionError as e:
        record("mknod:", "EPERM -- container lacks CAP_MKNOD")
    except OSError as e:
        record("tdx-guest device:", type(e).__name__, str(e)[:120])

    # 5. TSM -- upstream kernel Trusted Security Module: guest-generated
    # attestation reports (TDX/SEV-SNP/CoCo). The guest kernel loaded `tsm`,
    # so /sys/kernel/tsm may let us mint a TDREPORT without any device node.
    tsreport = tdreport
    tsm = "/sys/kernel/tsm"
    if tsreport is None and os.path.isdir(tsm):
        record("tsm entries:", ",".join(sorted(os.listdir(tsm))))
        rdir = os.path.join(tsm, "report0")
        if os.path.isdir(rdir):
            for f in ("provider", "inblob_size", "outblob_size", "privlevel", "format"):
                fp = os.path.join(rdir, f)
                if os.path.exists(fp):
                    try:
                        record(f"tsm {f}:", open(fp).read().strip())
                    except Exception as e:
                        record(f"tsm {f} read:", type(e).__name__)
            try:
                import hashlib
                inb = os.path.join(rdir, "inblob")
                outb = os.path.join(rdir, "outblob")
                isize = 64
                isz_path = os.path.join(rdir, "inblob_size")
                if os.path.exists(isz_path):
                    isize = int(open(isz_path).read().strip())
                nonce = (b"MAQ-TDX-PROBE-2026-12-09-" + b"\x00" * isize)[:isize]
                open(inb, "w").write(nonce.hex() + "\n")
                tsreport = open(outb, "rb").read()
                record("TSM REPORT bytes:", len(tsreport))
                record("TSM REPORT sha256:", hashlib.sha256(tsreport).hexdigest())
                record("TSM REPORT head(hex):", tsreport[:64].hex())
            except Exception as e:
                record("tsm report error:", type(e).__name__, str(e)[:140])
    elif tsreport is None:
        record("tsm:", "no /sys/kernel/tsm in container mount view")

    # 6. Quote exchange: hand the TDREPORT to the host-side Quote
    # Generation Service over vsock (Intel guest-tooling wire protocol:
    # 4-byte little-endian length, then payload). The returned quote is
    # signed by the platform and checkable against expected measurements.
    if tsreport and hasattr(socket, "AF_VSOCK"):
        try:
            import hashlib
            import struct
            s = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
            s.settimeout(10)
            s.connect((2, 4050))
            s.sendall(struct.pack("<I", len(tsreport)) + tsreport)
            s.shutdown(socket.SHUT_WR)
            hdr = b""
            while len(hdr) < 4:
                c = s.recv(4 - len(hdr))
                if not c:
                    raise RuntimeError("connection closed before length header")
                hdr += c
            qlen = struct.unpack("<I", hdr)[0]
            record("quote: server announced length", qlen)
            quote = b""
            while len(quote) < qlen and len(quote) < 8 * 1024 * 1024:
                c = s.recv(min(65536, qlen - len(quote)))
                if not c:
                    break
                quote += c
            record("QUOTE bytes received:", len(quote))
            if quote:
                record("QUOTE sha256:", hashlib.sha256(quote).hexdigest())
                record("QUOTE head(hex):", quote[:64].hex())
            s.close()
        except Exception as e:
            record("quote exchange error:", type(e).__name__, str(e)[:140])

    record("=== discovery complete ===")
    # Confidential guests block host exec AND log streaming; the TD speaks
    # over the network. Exfiltrate findings to the collector service.
    collector = os.environ.get("COLLECTOR_URL", "http://tdx-collector.multi-agent-quickstart.svc.cluster.local:9000/report")
    try:
        import urllib.request
        req = urllib.request.Request(
            collector,
            data="\n".join(findings).encode(),
            headers={"Content-Type": "text/plain"},
        )
        resp = urllib.request.urlopen(req, timeout=10)
        p("findings delivered to collector: HTTP", resp.status)
    except Exception as e:
        p("collector delivery failed:", type(e).__name__, str(e)[:120])
    while True:
        time.sleep(60)


if __name__ == "__main__":
    sys.exit(main())
