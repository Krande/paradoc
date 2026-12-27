"""The server image and its Helm chart agree on the unprivileged user they run as."""

import pathlib
import re

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
CHART = ROOT / "deploy" / "helm" / "paradoc-frontend"


@pytest.mark.skipif(not (ROOT / "Dockerfile").is_file(), reason="needs the repository's Dockerfile and chart")
def test_image_and_chart_use_the_same_numeric_user():
    yaml = pytest.importorskip("yaml")
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    # The last one counts, and Kubernetes' runAsNonRoot can only check a number.
    uid, gid = re.findall(r"^USER (\d+):(\d+)$", dockerfile, re.MULTILINE)[-1]
    assert int(uid) > 0 and int(gid) > 0
    assert f"useradd --uid {uid} --gid {gid} " in dockerfile
    assert f"install -d -o {uid} -g {gid} /data/bundle" in dockerfile

    values = yaml.safe_load((CHART / "values.yaml").read_text(encoding="utf-8"))
    pod = values["podSecurityContext"]
    assert pod["runAsNonRoot"] is True
    assert (pod["runAsUser"], pod["runAsGroup"], pod["fsGroup"]) == (int(uid), int(gid), int(gid))
    assert values["securityContext"]["allowPrivilegeEscalation"] is False

    deployment = (CHART / "templates" / "deployment.yaml").read_text(encoding="utf-8")
    for name in ("podSecurityContext", "securityContext"):
        assert f".Values.{name} " in deployment
