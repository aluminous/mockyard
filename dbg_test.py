import re
import json, sys, shutil, tempfile
from pathlib import Path
from tests.spinnaker.features import FEATURES, replay
from tests.spinnaker.harness import running
from tests.spinnaker.test_features import artifact_setup, ARTS
from tests.spinnaker.ghes_helper import ghes_repo
from tests.spinnaker.scenarios import RECORDED_REPO
from mockyard.spinnaker.config import ArtifactAccount
case = ARTS / sys.argv[1]
with running(scale=0.01) as h, tempfile.TemporaryDirectory() as tmp:
    setup = artifact_setup(h, case)
    with ghes_repo(Path(tmp), dict(setup["kustomizeFiles"])) as (_, url, sha):
        h.emu.config.accounts.artifacts.append(ArtifactAccount("gitea", "gitrepo"))
        h.emu.config.git_cache = str(Path(tmp) / "git-cache")
        def to_ghes(body):
            text = json.dumps(body).replace(RECORDED_REPO, url).replace(
                h.rewrite(RECORDED_REPO), url)
            return json.loads(re.sub(r'(?<=")[0-9a-f]{40}(?=")', sha, text))
        r = replay(h, case, transform=to_ghes)
        a = r.actual("run")
        for s in a["stages"]:
            print(s["name"], s["status"], json.dumps(s["context"].get("exception"))[:900])
