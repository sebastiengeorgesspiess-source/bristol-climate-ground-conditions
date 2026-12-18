"""Offline checks for Git snapshots, messages, refs and ZIP contents."""
import argparse
import bisect
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import zipfile
from urllib.parse import unquote

# Last audited main, to bound first pushes without suppressing changes to old files.
# Always scan the tip, even for a tag pointing to an old commit.
BASE = "d26972b55ef5dd8c98fdaabb16a5e6ea7c1900ce"
LIMIT = 64 * 1024 * 1024
ENV = dict(os.environ, GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1")
PRIVATE = re.compile(
    r"(?i)(?:^|/)(?:[^/]+\.env|\.env(?:\.[^/]*)?|\.netrc|\.npmrc|\.pypirc|\.htpasswd|"
    r"id_rsa|id_ed25519|id_ecdsa|id_dsa|(?:service[-_]?account|credentials|secrets?)"
    r"(?:\.[^/]+)?|[^/]+\.(?:pem|key|p12|pfx|jks|keystore|kdbx|ppk))$")
VALUE = re.compile(
    r"""(?ix)(?<![\w])(?:[\w.-]+[_.-])?(?:password|passwd|passwort|passphrase|pwd|"""
    r"""api[_.-]?key|secret|client[_-]?secret|(?:access|refresh|api|auth|bearer)[_-]?token|"""
    r"""token|access[_-]?key|private[_-]?key|map[_-]?key|app[_-]?secret|authorization|"""
    r"""access[_-]?code|passcode|zugangscode|x-api-key)['"]?\s*(?:=>?|:)\s*"""
    r"""(?:[rRfFbB]{0,2}(['"\x60])([^\r\n]{1,512}?)\1|([^\s,;(){}\[\]'"<>\x60]+))""")
QUERY = re.compile(r"""(?i)[?&](?:key|sig|api[_-]?key|access_token|token|secret|password|auth|signature)=([a-z0-9_./+%-]{4,})""")
PATTERNS = {
    "CARTO": rb"(?i)\bcb[0-9]+_[a-z0-9_-]{20,}",
    "private key": rb"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY(?: BLOCK)?-----",
    "authorization header": rb"(?i)\b(?:bearer|basic)[ \t]+[a-z0-9_.+/=-]{16,}",
    "URL credentials": rb"(?i)\b[a-z][a-z0-9+.-]*://[^/:\s@{}$]+:[^/@\s{}$]+@",
    "provider token pattern": rb"(?:gh[pousr]_|github_pat_|glpat-|xox[baprs]-|AIza|sk-proj-|sk-ant-|hf_)[A-Za-z0-9_-]{18,}",
    "JWT": rb"\beyJ[\w-]{10,}\.[\w-]{6,}\.[\w-]{10,}",
}
PATTERNS = {k: re.compile(v) for k, v in PATTERNS.items()}


class Stop(Exception):
    pass


def git(*args):
    p = subprocess.run(["git", *args], capture_output=True, env=ENV, timeout=90)
    if p.returncode:
        raise Stop("Git could not read the requested objects.")
    return p.stdout


def present(oid):
    if not re.fullmatch(r"[0-9a-f]{40}", oid) or oid == "0" * 40:
        return False
    return subprocess.run(["git", "cat-file", "-e", oid], capture_output=True,
                          env=ENV, timeout=30).returncode == 0


def template(v):
    return re.fullmatch(
        r"(?i)(?:YOUR_[A-Z0-9_]*(?:KEY|TOKEN|PASSWORD)|<[\w -]+>|"
        r"\$\{[\w.]+\}|\$[A-Z_]\w*|\{[\w.]+\}|(?:Bearer|Basic) \{[\w.]+\})", v)


def check_text(raw, location):
    for label, pattern in PATTERNS.items():
        found = pattern.search(raw)
        if found:
            line = raw.count(b"\n", 0, found.start()) + 1
            raise Stop(f"{label} at {location}, line {line}")
    if b"\0" in raw:
        return
    for i, line in enumerate(raw.decode("utf-8", "replace").split("\n"), 1):
        for m in QUERY.finditer(line):
            if not template(m[1]):
                raise Stop(f"URL parameter at {location}, line {i}")
        for m in VALUE.finditer(line):
            v = (m[2] or m[3]).strip()
            if not v or template(v):
                continue
            if m[3] and (v in ("None", "null", "true", "false", "os.getenv", "os.environ.get",
                                "os.environ", "credentials", "getenv") or
                         v.startswith(("process.env.", "self.", "args.", "config.", "settings."))):
                continue
            raise Stop(f"Possible credential at {location}, line {i}")


def scanner():
    binary = os.environ.get("SECRET_GUARD_BINARY") or shutil.which("gitleaks")
    if not binary or not Path(binary).is_file():
        raise Stop("Gitleaks not found. See .github/SECRET-CHECKS.md.")
    return str(Path(binary).resolve())


class Batch:
    def __init__(self):
        self.parts, self.positions, self.names = [], [], []
        self.lines = self.size = 0
        self.seen = set()

    def add(self, name, data, depth=0):
        self.size += len(data)
        if self.size > 2 * LIMIT or depth > 4:
            raise Stop("Size or archive depth limit exceeded.")
        clean = name.replace("\\", "/")
        if PRIVATE.search(clean) and not re.search(r"(?i)\.env\.(?:example|sample|template)$", clean):
            raise Stop("Private file type in the proposed changes.")
        check_text(clean.encode(), "a path or ref")
        label = re.sub(r"[^a-zA-Z0-9_/.-]|[\w-]{24,}", "?", clean)[:125]
        if data.startswith(b"PK\x03\x04") or clean.lower().endswith((".zip", ".jar", ".apk", ".docx", ".xlsx", ".pptx")):
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                if len(z.infolist()) > 5000:
                    raise Stop("Too many archive entries.")
                if z.comment:
                    self.add("archive comment", z.comment, depth+1)
                for item in z.infolist():
                    if item.flag_bits & 1 or item.file_size > LIMIT or self.size + item.file_size > 2 * LIMIT:
                        raise Stop("Encrypted or oversized archive entry.")
                    if not item.is_dir():
                        self.add(clean+"!/"+item.filename, z.read(item), depth+1)
                    if item.comment:
                        self.add("archive comment", item.comment, depth+1)
            return
        if data.startswith((b"\xff\xfe", b"\xfe\xff")):
            data = data.decode("utf-16").encode()
        elif b"\0" in data:
            check_text(data, label)
            data = b"\n".join(re.findall(rb"[\t\x20-\x7e]{6,}", data))
        check_text(data, label)
        if b"%" in data:
            check_text(unquote(data.decode("utf8", "replace")).encode(), label)
        # Only this exact public climate column triggered generic-api-key.
        data = data.replace(b"key:'et0_fao_evapotranspiration_sum'", b"key:'weather_column'")
        chunk = data.replace(b"\r\n", b"\n") + b"\n\n"
        self.positions.append(self.lines + 1)
        self.names.append(label)
        self.lines += chunk.count(b"\n")
        self.parts.append(chunk)

    def run(self):
        if not self.parts:
            return
        with tempfile.TemporaryDirectory() as temp:
            p = subprocess.run([scanner(), "stdin", "--no-banner", "--no-color", "--redact=100",
                                "--ignore-gitleaks-allow", "--max-decode-depth=4",
                                "--report-format=json", "--report-path=-", "--exit-code=15"],
                               input=b"".join(self.parts), cwd=temp, capture_output=True,
                               env={k: v for k, v in ENV.items() if not k.upper().startswith("GITLEAKS_")},
                               timeout=120)
        if p.returncode == 15:
            f = json.loads(p.stdout)[0]
            pos = bisect.bisect_right(self.positions, int(f["StartLine"])) - 1
            raise Stop(f"Gitleaks {f['RuleID']} in {self.names[pos]}, line {f['StartLine']-self.positions[pos]+1}")
        if p.returncode or (p.stdout.strip() and json.loads(p.stdout)):
            raise Stop("Gitleaks could not complete the scan.")


    def tree(self, ref):
        objects = []
        for row in git("ls-tree", "-rz", "--full-tree", ref).split(b"\0"):
            if not row:
                continue
            head, path = row.split(b"\t", 1)
            mode, typ, oid = head.split()
            if typ != b"blob":
                raise Stop("Submodules require a separate review.")
            if (oid, path) not in self.seen:
                objects.append((oid, path))
                self.seen.add((oid, path))
        if not objects:
            return
        with subprocess.Popen(["git", "cat-file", "--batch"], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=ENV) as proc:
            try:
                for oid, path in objects:
                    proc.stdin.write(oid + b"\n")
                    proc.stdin.flush()
                    key, typ, n = proc.stdout.readline().split()
                    if key != oid or typ != b"blob" or int(n) > LIMIT:
                        raise Stop("Unsafe object or file larger than 64 MiB.")
                    data = proc.stdout.read(int(n))
                    if len(data) != int(n) or proc.stdout.read(1) != b"\n":
                        raise Stop("Incomplete object.")
                    self.add(path.decode("utf-8"), data)
            finally:
                proc.stdin.close()
                proc.stdout.close()
                if proc.wait(timeout=10):
                    raise Stop("Git object reader failed.")

    def history(self, new, old):
        if new == "0" * 40:
            return
        if not present(new) or git("rev-parse", "--is-shallow-repository").strip() != b"false":
            raise Stop("Need a complete clone and the requested commit.")
        while git("cat-file", "-t", new).strip() == b"tag":
            tag = git("cat-file", "tag", new)
            self.add("tag", tag)
            new = tag.splitlines()[0].split()[1].decode()
            if not present(new):
                raise Stop("Missing tag target.")
        if git("cat-file", "-t", new).strip() != b"commit":
            raise Stop("Expected a commit or a tag pointing to one.")
        self.tree(new)
        end = old if present(old) else BASE
        exclusions = ["^" + end] if present(end) else []
        revisions = set(git("rev-list", new, *exclusions).decode().splitlines())
        revisions.add(new)
        for commit in sorted(revisions):
            self.add("commit-" + commit[:8], git("cat-file", "commit", commit))
            if commit != new:
                self.tree(commit)


def install():
    # Keep the approved hook code outside the working tree, so switching
    # branches cannot silently replace the local implementation.
    if subprocess.run(["git", "config", "--get", "core.hooksPath"], capture_output=True).returncode != 1:
        raise Stop("Custom hooksPath found. Integrate manually.")
    hooks = Path(git("rev-parse", "--git-common-dir").decode().strip()).resolve() / "hooks"
    hooks.mkdir(exist_ok=True)
    guard = hooks / "spiess-secret-check.py"
    targets = [hooks / name for name in ("pre-commit", "commit-msg", "pre-push")]
    marker = "# spiess-secret-check v1"
    for path in [guard, *targets]:
        if path.is_symlink() or (path.exists() and marker not in path.read_text(encoding="utf8").splitlines()[:2]):
            raise Stop("Another hook is already installed. Nothing overwritten.")
    tool = scanner()
    if subprocess.run([tool, "version"], capture_output=True, timeout=15).returncode:
        raise Stop("Cannot run Gitleaks.")
    guard.write_bytes((marker + "\n").encode() + Path(__file__).read_bytes())
    for path in targets:
        script = "#!/bin/sh\n" + marker + "\n"
        script += "export SECRET_GUARD_BINARY=" + shlex.quote(Path(tool).as_posix()) + "\n"
        script += "exec " + shlex.quote(Path(sys.executable).as_posix()) + " -I -B "
        script += shlex.quote(guard.as_posix()) + " " + path.name
        script += ' "$1"\n' if path.name == "commit-msg" else "\n"
        path.write_bytes(script.encode("utf8"))
        path.chmod(0o755)
    print("Installed pre-commit, commit-msg and pre-push checks.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("install", "pre-commit", "commit-msg", "pre-push", "ci", "check"))
    parser.add_argument("file", nargs="?")
    args = parser.parse_args()
    batch = Batch()
    if args.mode == "install":
        return install()
    if args.mode == "commit-msg":
        batch.add("commit message", Path(args.file).read_bytes())
    elif args.mode == "pre-commit":
        batch.tree(git("write-tree").decode().strip())
    elif args.mode == "pre-push":
        for row in sys.stdin.buffer:
            local, new, remote, old = row.split()
            if new != b"0" * 40:
                batch.add("ref", remote)
                batch.history(new.decode(), old.decode())
    elif args.mode == "ci":
        batch.add("ref", os.environ["GITHUB_REF"].encode())
        batch.history(os.environ["CHECK_HEAD"], os.environ.get("CHECK_BASE", ""))
    else:
        batch.tree("HEAD")
    batch.run()
    print(f"Secret check passed ({len(batch.seen)} file versions).")


if __name__ == "__main__":
    try:
        main()
    except Stop as err:
        sys.exit(f"Blocked. {err} Remove sensitive data before publishing.")
    except Exception as err:
        sys.exit(f"Blocked. Scan incomplete ({type(err).__name__}). See .github/SECRET-CHECKS.md.")
