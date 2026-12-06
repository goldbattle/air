#!/usr/bin/env python3
"""Checks the shipped release APK (R8-shrunk) on an emulator, since R8 breakage only shows up at runtime.

    python tools/release_check.py                      # build HEAD's working tree and the last release, run all checks
    python tools/release_check.py --from v1.0.222      # upgrade from a specific tag or commit
    python tools/release_check.py --apk some.apk       # check this APK instead of building one
    python tools/release_check.py --serial emulator-5554

No instrumentation tests (they don't run against a shrunk APK): it drives the real app with adb, uiautomator and
share intents, and fails on any crash in `logcat -b crash` or a missing class/method in the app's log.

1. Fresh install: launch, every tab, an email shared in (importer), a screenshot shared in (ML Kit OCR).
2. Upgrade: installs the previous release (built in a git worktree), seeds flights by sharing a backup and links a
   mail account, upgrades to the new APK, and checks the flights, name and account survived.
3. Network, crypto, serialization: the upgraded app scans the linked account on a throwaway IMAP server on this
   machine, over TLS on port 993 (adb reverse). The password comes back out of the Android Keystore (AES-GCM), the
   scan runs in WorkManager, and the flight it finds is saved to and read back from JSON.

Needs a rooted emulator (any google_apis image, not Play Store) with Android 16+, and Pillow and cryptography (pip).
It WIPES the app's data and temporarily trusts a throwaway CA on the emulator (until the end of the run), so
never point it at your phone. Both APKs are built with CI=1 (no version bump) and signed with the debug key.
"""
import argparse
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import socketserver
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import screenshots as s  # noqa: E402  (adb and UI helpers)
from screenshots import PKG, ROOT, adb, back, nodes, share_text, shell, tab, tap_text  # noqa: E402

OUT = ROOT / "app" / "build" / "release_check"
FAILS: list[str] = []
EMAIL, PASSWORD = "jane.doe@example.com", "relcheckpass"


def check(ok: bool, what: str) -> None:
    print(f"  {'ok  ' if ok else 'FAIL'} {what}")
    if not ok:
        FAILS.append(what)


def sees(text: str, timeout: float = 15, prefix: bool = False) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if any(n[0].startswith(text) if prefix else text in n[0] for n in nodes()):
            return True
        time.sleep(1)
    return False


# ---------- Building ----------

def gradle(cwd: Path, *extra: str) -> Path:
    gradlew = cwd / ("gradlew.bat" if os.name == "nt" else "gradlew")
    subprocess.run([str(gradlew), "assembleRelease", "-q", *extra], cwd=cwd, check=True, env=dict(os.environ, CI="1"))
    return cwd / "app" / "build" / "outputs" / "apk" / "release" / "app-release.apk"


def git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, check=True, capture_output=True, text=True).stdout.strip()


def previous_release(ref: str | None) -> str:
    """The last release tag before the change being checked (the working tree, or HEAD if it's clean)."""
    if ref:
        return ref
    tag = git("describe", "--tags", "--abbrev=0", "--match", "v*", "HEAD")
    if git("rev-parse", f"{tag}^{{commit}}") == git("rev-parse", "HEAD") and not git("status", "--porcelain"):
        tag = git("describe", "--tags", "--abbrev=0", "--match", "v*", "HEAD~1")
    return tag


def build_previous(ref: str) -> Path:
    sha = git("rev-parse", "--short", f"{ref}^{{commit}}")
    apk = OUT / f"prev-{sha}.apk"
    if apk.exists():
        return apk
    wt = OUT / "worktree"
    shutil.rmtree(wt, ignore_errors=True)
    git("worktree", "prune")
    git("worktree", "add", "--detach", str(wt), sha)
    try:
        shutil.copy(ROOT / "local.properties", wt / "local.properties")
        print(f"Building {ref} ({sha}) in a worktree...")
        shutil.copy(gradle(wt, "--no-daemon"), apk)  # no daemon left holding the worktree's files open
    finally:
        shutil.rmtree(wt, ignore_errors=True)
        git("worktree", "prune")
    return apk


# ---------- Throwaway IMAP server over TLS ----------

LOG: list[str] = []
MAIL = """Your trip is confirmed.
Confirmation #: TESTAB
Passenger: Jane Q Doe

Flight DL 1234
Tue, Oct 20, 2026
Pittsburgh (PIT) 7:05 AM - Atlanta (ATL) 9:12 AM
Seat 21C
"""
HEAD = ('From: "Delta Air Lines" <deltaairlines@t.delta.com>\r\nTo: jane.doe@example.com\r\n'
        "Subject: Your flight receipt PIT to ATL\r\nMessage-ID: <abc123@delta.example>\r\n\r\n")
BODY = '("TEXT" "PLAIN" ("CHARSET" "UTF-8") NIL NIL "8BIT" %d 9 NIL NIL NIL NIL)' % len(MAIL)


def lit(t: str) -> bytes:
    b = t.encode()
    return b"{%d}\r\n" % len(b) + b


class Imap(socketserver.StreamRequestHandler):
    """Just enough IMAP (Gmail flavor) for one account with one Delta receipt, UID 101. Logs each command."""

    def handle(self):
        w = self.wfile.write
        w(b"* OK [CAPABILITY IMAP4rev1 X-GM-EXT-1] ready\r\n")
        for raw in self.rfile:
            tag, _, rest = raw.decode("latin-1").rstrip("\r\n").partition(" ")
            cmd = rest.upper()
            LOG.append(rest)
            if cmd.startswith("CAPABILITY"):
                w(b"* CAPABILITY IMAP4rev1 X-GM-EXT-1\r\n")
            elif cmd.startswith("LIST"):
                w(b'* LIST (\\HasNoChildren) "/" "INBOX"\r\n* LIST (\\All \\HasNoChildren) "/" "[Gmail]/All Mail"\r\n')
            elif cmd.startswith("EXAMINE"):
                w(b"* 1 EXISTS\r\n* OK [UIDVALIDITY 7] ok\r\n* OK [UIDNEXT 102] ok\r\n")
            elif cmd.startswith("UID SEARCH"):
                w(b"* SEARCH 101\r\n")
            elif cmd.startswith("UID FETCH") and "101" in cmd.split()[2].split(","):
                if "BODYSTRUCTURE" in cmd:
                    w(f'* 1 FETCH (UID 101 INTERNALDATE "01-Oct-2026 10:00:00 -0400" BODYSTRUCTURE {BODY} '
                      f"BODY[HEADER.FIELDS (FROM TO SUBJECT MESSAGE-ID)] ".encode() + lit(HEAD) + b")\r\n")
                else:
                    w(b"* 1 FETCH (UID 101 BODY[1] " + lit(MAIL) + b")\r\n")
            elif cmd.startswith("LOGOUT"):
                w(f"* BYE\r\n{tag} OK bye\r\n".encode())
                return
            w(f"{tag} OK done\r\n".encode())


def start_imap() -> tuple[Path, int]:
    """Serves IMAP over TLS on a free local port with a fresh self-signed cert for localhost; returns both."""
    from cryptography import x509  # pip install cryptography
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    OUT.mkdir(parents=True, exist_ok=True)
    cert, key = OUT / "ca.pem", OUT / "ca.key"
    k = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "Air release check")])
    now = dt.datetime.now(dt.timezone.utc)
    c = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(k.public_key())
         .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(hours=1))
         .not_valid_after(now + dt.timedelta(days=2))
         .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
         .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
         .sign(k, hashes.SHA256()))
    cert.write_bytes(c.public_bytes(serialization.Encoding.PEM))
    key.write_bytes(k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                    serialization.NoEncryption()))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)

    class Server(socketserver.ThreadingTCPServer):
        daemon_threads = True

        def get_request(self):
            sock, addr = super().get_request()
            return ctx.wrap_socket(sock, server_side=True), addr

    srv = Server(("127.0.0.1", 0), Imap)  # a free port: a leftover server can't answer in its place
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return cert, srv.server_address[1]


CACERTS = "/apex/com.android.conscrypt/cacerts"


def trust(cert: Path) -> None:
    """Adds [cert] to the system CAs for apps started from now on: a copy of the store with it added, bind-mounted
    over Conscrypt's in zygote's mount namespace (Android 14+ reads CAs from the APEX). Gone on reboot or untrust()."""
    from cryptography import x509
    # The store's file name is OpenSSL's subject_hash_old: the first 4 bytes of MD5(DER subject), little-endian.
    der = x509.load_pem_x509_certificate(cert.read_bytes()).subject.public_bytes()
    h = "%08x" % int.from_bytes(hashlib.md5(der).digest()[:4], "little")
    untrust()  # a killed run's mount
    adb("push", str(cert), "/data/local/tmp/rc-ca.pem")
    shell(f"rm -rf /data/local/tmp/rc-ca && mkdir /data/local/tmp/rc-ca && cp {CACERTS}/* /data/local/tmp/rc-ca/ && "
          f"cp /data/local/tmp/rc-ca.pem /data/local/tmp/rc-ca/{h}.0 && chmod 755 /data/local/tmp/rc-ca && "
          "chmod 644 /data/local/tmp/rc-ca/* && chcon -R u:object_r:system_security_cacerts_file:s0 /data/local/tmp/rc-ca && "
          f"for p in $(pidof zygote64 zygote); do nsenter --mount=/proc/$p/ns/mnt -- mount --bind /data/local/tmp/rc-ca {CACERTS}; done")


def untrust() -> None:
    shell(f"for p in $(pidof zygote64 zygote); do nsenter --mount=/proc/$p/ns/mnt -- umount {CACERTS} 2>/dev/null; done; "
          "rm -rf /data/local/tmp/rc-ca", check=False)


# ---------- App ----------

def fresh(apk: Path) -> None:
    adb("uninstall", PKG, check=False)
    adb("install", str(apk))
    shell(f"pm grant {PKG} android.permission.POST_NOTIFICATIONS", check=False)


def launch() -> None:
    shell(f"am force-stop {PKG}; am start -W -n {PKG}/.MainActivity")
    time.sleep(4)


def no_breakage(where: str) -> None:
    """Fails on a crash, a dead process, or a class/method R8 removed showing up in the app's log."""
    crash = adb("logcat", "-b", "crash", "-d")
    check(PKG not in crash, f"{where}: no crash in logcat -b crash" + (f"\n{crash[-3000:]}" if PKG in crash else ""))
    uid = re.search(r"userId=(\d+)", shell(f"dumpsys package {PKG}", check=False))
    log = adb("logcat", "-d", f"--uid={uid.group(1)}", check=False) if uid else ""
    bad = [ln for ln in log.splitlines() if re.search(r"ClassNotFound|NoClassDefFound|NoSuchMethod|NoSuchField|"
                                                     r"AbstractMethodError|InstantiationException|ProGuard|R8", ln)]
    check(not bad, f"{where}: no missing classes or methods in the app's log" + ("\n    " + "\n    ".join(bad[:10]) if bad else ""))
    check(bool(shell(f"pidof {PKG}", check=False).strip()), f"{where}: app still running")
    adb("logcat", "-b", "all", "-c", check=False)


def import_image(text: str) -> None:
    """Imports a rendered screenshot of [text] through Settings > Import > From a file and the system file picker
    (the only way a non-debuggable app gets read access to a file the shell put there)."""
    from PIL import Image, ImageDraw, ImageFont  # pip install pillow
    img = Image.new("RGB", (1080, 900), "white")
    try:
        font = ImageFont.truetype("arial.ttf", 48)
    except OSError:
        font = ImageFont.load_default(48)
    ImageDraw.Draw(img).multiline_text((60, 60), text, fill="black", font=font, spacing=24)
    png = OUT / "boarding.png"
    img.save(png)
    name = f"rc-{int(time.time())}.png"
    adb("push", str(png), f"/sdcard/Download/{name}")
    shell(f"am broadcast -a android.intent.action.MEDIA_SCANNER_SCAN_FILE -d file:///sdcard/Download/{name}", check=False)
    tab("Settings")
    tap_text("Import")
    tap_text("From a file")
    if not tap_text(name, timeout=15):  # Recent, else browse to Downloads
        tap_text("Downloads", timeout=5) or (tap_text("Show roots") and tap_text("Downloads"))
        tap_text(name)


def open_mail() -> None:
    """Settings > Import > Gmail, the mail accounts page."""
    tab("Settings")
    tap_text("Import")
    tap_text("Gmail")


def link_mail() -> None:
    """Links EMAIL on localhost through the add-account page, another IMAP server."""
    open_mail()
    if not sees("Not Gmail?", timeout=3, prefix=True):  # opens straight onto Add Account with no accounts yet
        tap_text("Add account", timeout=5)
    for _ in range(3):  # a slow (low-RAM) device can drop the tap
        tap_text("Not Gmail? Use another IMAP server")
        if sees("imap.example.com", timeout=5):
            break
    for hint, value in [("you@gmail.com", EMAIL), ("16 letters", PASSWORD), ("imap.example.com", "localhost")]:
        tap_text(hint)
        shell(f"input text '{value}'")
        time.sleep(1.5)  # Compose drops the last keys if focus moves on too soon
    tap_text("Link account")
    time.sleep(6)


# ---------- Checks ----------

def fresh_install(apk: Path) -> None:
    print("\n1. Fresh install")
    fresh(apk)
    adb("logcat", "-b", "all", "-c", check=False)
    launch()
    for t in ["Flights", "Friends", "Passport", "Settings", "Flights"]:
        tab(t)
        time.sleep(1.5)
    check(sees("Flights"), "home screen shows")
    no_breakage("launch and tabs")

    share_text("Your trip is confirmed.\nConfirmation #: RCHK01\n\nFlight UA 9301\nSat, Dec 19, 2026\n"
               "San Francisco (SFO) 7:00 AM - Boston (BOS) 3:35 PM\nSeat 21C\n")
    check(sees("UA 9301") and sees("RCHK01"), "shared email is read into the import review")
    back()
    launch()

    import_image("Boarding pass\nDL 9302\nMon, Dec 21, 2026\nATL to BOS\nDeparts 8:15 AM\nSeat 14A")
    check(sees("DL 9302", timeout=40), "screenshot is read by on-device OCR (ML Kit)")
    no_breakage("import and OCR")


def upgrade(prev: Path, apk: Path, prev_name: str) -> None:
    print(f"\n2. Upgrade from {prev_name}")
    fresh(prev)
    launch()
    today = dt.date.today()
    seed = [s.flight("UA", 9101, today + dt.timedelta(days=10), "SFO", "BOS", "07:00", "15:35", seat="21C", booking="RCSEED"),
            s.flight("DL", 9102, today + dt.timedelta(days=20), "BOS", "ATL", "09:15", "12:10"),
            s.flight("WN", 9103, today - dt.timedelta(days=30), "OAK", "LAS", "07:15", "08:45")]
    share_text(json.dumps({"app": "air", "version": 1, "name": "Rel Check", "flights": seed}))
    time.sleep(6)
    launch()
    check(sees("UA 9101") and sees("DL 9102"), "old version shows the seeded flights")
    link_mail()
    check(any(c.upper().startswith("LOGIN") for c in LOG), "old version signs in to the local IMAP server over TLS")
    check(sees(EMAIL, timeout=5), "old version lists the linked account")

    adb("logcat", "-b", "all", "-c", check=False)
    adb("install", "-r", str(apk))
    launch()
    check(sees("UA 9101") and sees("DL 9102"), "seeded upcoming flights survive the upgrade")
    tab("Settings")
    check(sees("Rel Check"), "traveler name (SharedPreferences) survives the upgrade")
    no_breakage("upgrade launch")

    print("\n3. Mail scan after the upgrade (network, TLS, Keystore, WorkManager, JSON)")
    LOG.clear()
    open_mail()
    check(sees(EMAIL), "linked account survives the upgrade")
    tap_text("Scan now")
    end = time.time() + 60
    while time.time() < end and not any("BODY.PEEK[1]" in c.upper() for c in LOG):
        time.sleep(1)
    logins = [c for c in LOG if c.upper().startswith("LOGIN")]
    check(bool(logins) and PASSWORD in logins[0], "scan signs in with the password decrypted from the Keystore")
    check(any("BODY.PEEK[1]" in c.upper() for c in LOG), "scan searches and downloads the receipt")
    time.sleep(3)
    launch()
    open_mail()
    check(tap_text("Flights found in email", timeout=10) and sees("DL 1234"), "found flight is saved and listed (mail.json)")
    no_breakage("mail scan")


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apk", type=Path, help="check this APK instead of building the working tree")
    ap.add_argument("--from", dest="ref", help="release tag or commit to upgrade from (default: the last release)")
    ap.add_argument("--serial", help="emulator to use (default: the only one attached)")
    args = ap.parse_args()

    if args.serial:
        os.environ["ANDROID_SERIAL"] = args.serial
    if not shell("getprop ro.kernel.qemu", check=False).strip() and "emu" not in shell("getprop ro.product.device"):
        sys.exit("Not an emulator: this check wipes app data and changes trusted CAs. Use --serial emulator-NNNN.")
    adb("root")
    time.sleep(3)
    adb("wait-for-device")
    # Another app's picture-in-picture window would sit over the fields this taps; swipe it away.
    for task in re.findall(r"Task\{\w+ #(\d+)[^}]*mode=pinned", shell("dumpsys activity activities")):
        print(f"Closing picture-in-picture task {task}")
        shell(f"am stack remove {task}", check=False)

    OUT.mkdir(parents=True, exist_ok=True)
    apk = args.apk
    if not apk:
        print("Building the release APK...")
        apk = OUT / "new.apk"
        shutil.copy(gradle(ROOT), apk)
    ref = previous_release(args.ref)
    prev = build_previous(ref)
    print(f"New: {apk} ({apk.stat().st_size:,} bytes)\nPrevious: {ref} ({prev.stat().st_size:,} bytes)")

    cert, port = start_imap()
    adb("reverse", "tcp:993", f"tcp:{port}")
    trust(cert)
    try:
        fresh_install(apk)
        upgrade(prev, apk, ref)
    finally:
        adb("reverse", "--remove", "tcp:993", check=False)
        untrust()
    print(f"\n{'PASS' if not FAILS else f'FAIL ({len(FAILS)})'}")
    for f in FAILS:
        print(f"  - {f.splitlines()[0]}")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
