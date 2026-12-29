"""Offline RC acceptance. Run in an isolated environment with the installed wheel."""
import base64
from importlib.metadata import version
import json
from pathlib import Path
import tempfile
import zipfile

from career_market_intelligence.analytics.snapshot import ROLES, read_market, DATA
from career_market_intelligence.interfaces.pilot_links import FILENAME, read_links
from career_market_intelligence.interfaces.pilot import analyze, market_summary, rules, BundleProvider
from career_market_intelligence.interfaces.release_assets import CATALOG, install


def check(condition, message):
    if not condition:
        raise ValueError(message)


def verify(work, dist):
    config = json.loads(CATALOG.read_bytes())
    check(config == json.loads((dist/"catalog.json").read_bytes()),"Wrong installed wheel")
    for kind, asset in config["assets"].items():
        path = dist/asset["name"]
        with zipfile.ZipFile(path) as z:
            for n in ("NOTICE","LICENSE","LICENSE-MIT-HISTORY"):
                check(z.read(n)==(dist.parent/n).read_bytes(),n)
        def local_response(url,timeout):
            check(url.endswith("/v"+config["version"]+"/"+asset["name"]),"Wrong release URL")
            response = path.open("rb")
            response.geturl = lambda: url
            return response
        installed = install(kind,work,fetch=local_response)
        check(installed == install(kind,work,fetch=None),"Cache missed")
        if kind=="market":
            loaded = read_market(installed/"market.json",installed/"vocabulary.json")
            check(loaded[2]==read_market()[2],"Embedded market differs")
            links = read_links(DATA.parent / FILENAME, loaded)
            check(bool(links) == version("career-market-intelligence").endswith("+links"),
                  "Unexpected link index in installed package")
            print("Validated links", len(links))
        else:
            model = BundleProvider(installed)
    check(tuple(model.model.roles.values()) == ROLES,"Incompatible role codes")
    provider = rules(loaded)
    market = loaded[0]
    for index, role in enumerate(ROLES):
        resume = dict(ext=".txt", data=base64.b64encode(b"Experience: Python development, Linux administration and SQL testing.").decode())
        r = analyze(dict(consent=True,resume=resume,prepared=True,role=role,jobs=[]),provider,loaded)
        check(market_summary(loaded,role)["count"] == len(r["rows"]), "Report mismatch")
        check(r["matched"]==sum(index in v.roles for v in market.rows),"Role mismatch")
        check(r["total"]==len(market.rows) and "Вся выборка" in r["html"],"Wrong market")
        print(role,r["matched"])
    print("Unknown",sum(not r.roles for r in market.rows))
    print("Verified",len(market.rows),"records")


if __name__=="__main__":
    with tempfile.TemporaryDirectory() as work:
        verify(Path(work),Path(__file__).resolve().parents[1]/"dist")
