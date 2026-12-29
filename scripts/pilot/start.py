"""Bootstrap the unpacked pilot in its own virtual environment."""
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import venv


def main():
    # Windows runners and redirected terminals can default to a non-Cyrillic code page.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    if not (3, 11) <= sys.version_info[:2] <= (3, 14):
        raise SystemExit("Требуется Python 3.11–3.14.")
    root = Path(__file__).resolve().parent
    for line in (root / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        expected, filename = line.split("  ", 1)
        if hashlib.sha256((root / filename).read_bytes()).hexdigest() != expected:
            raise SystemExit("Файл изменён. Распакуйте архив заново.")
    wheel, = root.glob("career_market_intelligence-*.whl")
    env = root / f".venv-{sys.version_info.major}.{sys.version_info.minor}"
    exe = env / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    stamp = env / ".installed"
    fingerprint = hashlib.sha256(wheel.read_bytes()).hexdigest()
    with_model = any(arg in {"--download-model","--bundle"} or arg.startswith("--bundle=") for arg in sys.argv[1:])
    if with_model:
        fingerprint += "-model"
    if not exe.exists() or not stamp.exists() or stamp.read_text() != fingerprint:
        print("Подготовка CMI. Для установки зависимостей может понадобиться интернет.", flush=True)
        venv.create(env, with_pip=True)
        subprocess.run([exe, "-I", "-X", "utf8", "-m", "pip", "install", "--disable-pip-version-check",
                        "--only-binary=:all:", "-c", root / "requirements.txt",
                        str(wheel) + ("[local-inference]" if with_model else "")], check=True)
        subprocess.run([exe, "-I", "-X", "utf8", "-m", "pip", "check"], check=True)
        stamp.write_text(fingerprint)
    if sys.argv[1:] == ["--check"]:
        return subprocess.call([exe, "-I", "-X", "utf8", "-c",
            "from career_market_intelligence.interfaces.pilot import rules,server;"
            "server(rules()).server_close();"
            "print('CMI OK')"])
    return subprocess.call([exe, "-I", "-X", "utf8", "-m", "career_market_intelligence.interfaces.cli",
                            "pilot", *sys.argv[1:]])


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        pass
    except (OSError, subprocess.CalledProcessError) as error:
        raise SystemExit(f"Проверьте Python, доступ к сети и права на папку. {error}")
