"""Build on each target platform, using an isolated Python with the RC wheel installed."""
from importlib.metadata import distributions, version
from pathlib import Path
import os
import platform
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "dist"


def run(*args, **kwargs):
    subprocess.run(args,check=True,**kwargs)


def main(work):
    installed = version("career-market-intelligence")
    linked = installed.endswith("+links")
    out = ROOT / "private/release-review/colleagues" if linked else OUT
    variant = installed.removesuffix("+links") + ("-colleagues" if linked else "")
    tag = "CMI-" + variant + "-" + platform.system() + "-" + platform.machine()
    stage = work/"staging"
    stage.mkdir()
    run(sys.executable,"-m","PyInstaller","--onedir","--console","--noupx","--name","CMI",
        "--distpath", stage,"--workpath",work/"build","--specpath",work,
        "--copy-metadata","pypdf","--collect-data","career_market_intelligence",
        "--add-data",str(ROOT/"examples/role_signals.json")+":.",
        "--hidden-import","safetensors.numpy","--hidden-import","tokenizers",
        "--exclude-module","huggingface_hub","--exclude-module","torch",
        ROOT/"scripts/pilot/native.py", cwd=work)
    app = stage/"CMI"
    for name in ("NOTICE","LICENSE","LICENSE-MIT-HISTORY"):
        shutil.copyfile(ROOT/name,app/name)
    notices = app/"third-party"
    notices.mkdir()
    for dist in distributions():
        for f in dist.files or []:
            if ".dist-info/" in str(f) and f.name.lower().startswith(("license","copying","notice","copyright")):
                dest = notices/dist.name/Path(str(f).split(".dist-info/",1)[1])
                dest.parent.mkdir(exist_ok=True,parents=True)
                shutil.copyfile(dist.locate_file(f),dest)
    license_file = Path(sys.base_prefix)/"lib"/("python"+platform.python_version_tuple()[0]+"."+platform.python_version_tuple()[1])/"LICENSE.txt"
    if not license_file.exists():
        license_file = Path(sys.base_prefix)/"LICENSE.txt"
    shutil.copyfile(license_file,notices/"Python-LICENSE.txt")
    exe = app/("CMI.exe" if os.name=="nt" else "CMI")
    indices = list(app.rglob("CMI-local-links.json"))
    if len(indices) != int(linked):
        raise ValueError("Unexpected link index in native app")
    run(exe,"--check",cwd=work)
    out.mkdir(parents=True,exist_ok=True)
    (app/"README.txt").write_text("Откройте CMI. Для завершения сеанса используйте кнопку в браузере. "
        "Снимок — историческая аналитика. Для подключения проверенных весов запустите CMI --bundle путь/к/model. "
        "Для загрузки модели из GitHub Releases используйте --download-model.",encoding="utf-8")
    if linked:
        with (app / "README.txt").open("a", encoding="utf-8") as note:
            note.write("\nПосле сравнения с резюме нажмите название площадки под номером позиции. "
                       "Браузер откроет исходное объявление в новой вкладке. Для перехода нужен интернет. "
                       "Вход на сайт может быть обязательным. Вакансия может быть закрыта. "
                       "Персональный отчёт также содержит ссылки.")
    if sys.platform=="darwin":
        launcher = app/"Открыть CMI.command"
        launcher.write_text('#!/bin/sh\ncd "$(dirname "$0")" || exit 1\nexec ./CMI "$@"\n')
        launcher.chmod(0o755)
        run("ditto","-c","-k","--keepParent",app,out/(tag+".zip"))
        image = work/"staging.dmg"
        run("hdiutil","makehybrid","-hfs","-hfs-volume-name","CMI","-o",image,stage)
        run("hdiutil","convert",image,"-format","UDZO","-ov","-o",out/(tag+".dmg"))
        run("hdiutil","verify",out/(tag+".dmg"))
    elif sys.platform=="win32":
        shutil.make_archive(str(out/tag),"zip",stage)
        run("iscc","/DSource="+str(app),"/DOutput="+str(out),"/DTag="+tag,ROOT/"scripts/pilot/windows.iss")
    else:
        run("tar","-czf",out/(tag+".tar.gz"),"-C",stage,"CMI")
        launcher = app/"AppRun"
        launcher.write_text('#!/bin/sh\nexec "$(dirname "$0")/CMI" "$@"\n')
        launcher.chmod(0o755)
        (app/"cmi.desktop").write_text("[Desktop Entry]\nName=CMI\nExec=CMI\nIcon=cmi\nType=Application\nCategories=Office;\n")
        (app/"cmi.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg" width="128" height="128"><rect width="128" height="128" rx="24" fill="#00695d"/><text x="15" y="80" fill="white" font-size="46">CMI</text></svg>')
        run("appimagetool",app,out/(tag+".AppImage"))
    import hashlib
    for path in out.glob(tag+"*"):
        if path.suffix!=".sha256":
            with path.open("rb") as stream:
                checksum = hashlib.file_digest(stream,"sha256").hexdigest()
            path.with_suffix(path.suffix+".sha256").write_text(checksum+"  "+path.name+"\n",encoding="ascii")


if __name__=="__main__":
    with tempfile.TemporaryDirectory() as work:
        main(Path(work))
