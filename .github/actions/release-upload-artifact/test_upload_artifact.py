"""Drive release-upload-artifact's "Upload" step against a fake gcloud."""

import hashlib, json, os, pathlib, subprocess, tempfile, unittest
import yaml

ACTION_YML = pathlib.Path(__file__).resolve().parent / "action.yml"
PROJECT, LOCATION, REPOSITORY, PACKAGE = "my-proj", "asia-northeast1", "my-repo", "my-pkg"
RES = f"projects/{PROJECT}/locations/{LOCATION}/repositories/{REPOSITORY}/files"
URI = f"https://{LOCATION}-generic.pkg.dev/{PROJECT}/{REPOSITORY}/{PACKAGE}"
KEY = f"{RES}/{PACKAGE}:1.2.3:release%2Flatest%2Frelay-signer"

FAKE_GCLOUD = r'''#!/usr/bin/env python3
import json, os, pathlib, sys
p = pathlib.Path(os.environ["GCLOUD_STATE"])
st = json.loads(p.read_text())
cmd, f = sys.argv[1:4], dict(a[2:].split("=", 1) for a in sys.argv[4:])
def res(rel):
    fid = f"{f['package']}:{f['version']}:{rel}".replace("/", "%2F").replace("+", "%2B").replace("^", "%5E")
    return f"projects/{f['project']}/locations/{f['location']}/repositories/{f['repository']}/files/{fid}"
st["calls"].append([cmd[-1], f]); p.write_text(json.dumps(st))
if cmd == ["artifacts", "files", "list"]:
    if st.get("list_error"): sys.exit(st["list_error"])
    assert f.get("format") == "value(name)", f
    for name in st.get("listed", sorted(st["files"])): print(name)
elif cmd == ["artifacts", "generic", "download"]:
    if st.get("download_error"): sys.exit(st["download_error"])
    r = res(f["name"])
    if r not in st["files"]: sys.exit(f"ERROR: NOT_FOUND: {r}")
    (pathlib.Path(f["destination"]) / os.path.basename(f["name"])).write_text(st["files"][r])
elif cmd == ["artifacts", "generic", "upload"]:
    src = pathlib.Path(f["source"])
    rel = os.path.join(os.path.normpath(f["destination-path"]), src.name).replace(os.sep, "/") if f.get("destination-path") else src.name
    r = res(rel)
    if r in st["files"]: sys.exit(f"ERROR: ALREADY_EXISTS: {r} (HTTP 409)")
    st["files"][r] = src.read_text(); p.write_text(json.dumps(st))
else:
    sys.exit(f"unexpected gcloud command: {sys.argv[1:]}")
'''


class ReleaseUploadArtifactGARTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="upload-artifact-test-")
        root = pathlib.Path(cls.tmp.name)
        [step] = [s for s in yaml.safe_load(ACTION_YML.read_text())["runs"]["steps"] if s.get("name") == "Upload"]
        assert step.get("shell") == "bash", step
        cls.script = root / "upload.sh"
        cls.script.write_text(step["run"])
        bin_dir, cls.run_tmp, cls.artifacts = root / "bin", root / "run-tmp", root / "artifacts"
        for d in (bin_dir, cls.run_tmp, cls.artifacts): d.mkdir()
        gcloud = bin_dir / "gcloud"
        gcloud.write_text(FAKE_GCLOUD); gcloud.chmod(0o755)
        cls.state_path, cls.out_path = root / "state.json", root / "output"
        cls.base_env = {
            **os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "TMPDIR": str(cls.run_tmp), "GCLOUD_STATE": str(cls.state_path),
            "GITHUB_OUTPUT": str(cls.out_path), "KIND": "artifact-registry",
            "PROJECT": PROJECT, "LOCATION": LOCATION, "REPOSITORY": REPOSITORY,
            "PACKAGE": PACKAGE, "BUCKET": "", "OBJECT": "",
        }

    @classmethod
    def tearDownClass(cls): cls.tmp.cleanup()

    def run_upload(self, *, filename="relay-signer", body="payload-v1", version="v1.2.3",
                   dest_path="", dry_run="false", files=None, listed=None,
                   list_error=None, download_error=None):
        fp = self.artifacts / filename
        fp.write_text(body)
        doc = {"files": dict(files or {}), "calls": [], "list_error": list_error, "download_error": download_error}
        if listed is not None: doc["listed"] = list(listed)
        self.state_path.write_text(json.dumps(doc)); self.out_path.write_text("")
        env = {**self.base_env, "FILE": str(fp), "SHA": hashlib.sha256(body.encode()).hexdigest(),
               "VERSION": version, "DEST_PATH": dest_path, "DRY_RUN": dry_run}
        res = subprocess.run(["bash", str(self.script)], text=True, capture_output=True, env=env)
        st = json.loads(self.state_path.read_text())
        self.assertEqual(list(self.run_tmp.iterdir()), [], "temp dir leaked")
        for c, fl in st["calls"]:
            if c == "download": self.assertFalse(pathlib.Path(fl["destination"]).parent.exists(), "temp dir leaked")
        out = dict(line.split("=", 1) for line in self.out_path.read_text().splitlines() if "=" in line)
        return res, out, [c[0] for c in st["calls"]], st

    def test_existing_matching_sha_skips_upload(self):
        for dest_path, version, key, rel in [
            ("release/latest", "v1.2.3", KEY, "release/latest/relay-signer"),
            ("release/latest/", "v1.2.3", KEY, "release/latest/relay-signer"),
            ("", "1.2.3", f"{RES}/{PACKAGE}:1.2.3:relay-signer", "relay-signer"),
        ]:
            with self.subTest(dest_path=dest_path):
                res, out, cmds, st = self.run_upload(version=version, dest_path=dest_path, files={key: "payload-v1"})
                self.assertEqual((res.returncode, out, cmds), (0, {"uri": f"{URI}/1.2.3/{rel}", "status": "exists"}, ["list", "download"]))
                self.assertEqual(st["calls"][1][1]["name"], rel)

    def test_existing_different_sha_and_download_error_fail_loudly(self):
        res, out, cmds, st = self.run_upload(body="rebuilt", dest_path="release/latest", files={KEY: "published"})
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("::error::", res.stdout)
        self.assertIn(hashlib.sha256(b"published").hexdigest(), res.stdout)
        self.assertEqual((out, cmds, st["files"][KEY]), ({}, ["list", "download"], "published"))
        dl, out, _, _ = self.run_upload(dest_path="release/latest", files={KEY: "payload-v1"}, download_error="ERROR: download boom")
        self.assertEqual((dl.returncode != 0, "download boom" in dl.stderr, out), (True, True, {}))

    def test_siblings_do_not_false_match_and_retry_skips(self):
        siblings = dict.fromkeys([
            f"{KEY}.sha256", f"{RES}/{PACKAGE}:1.2.3:extra%2Frelease%2Flatest%2Frelay-signer",
            f"{RES}/other-pkg:1.2.3:release%2Flatest%2Frelay-signer",
            f"{RES}/{PACKAGE}:1.2.4:release%2Flatest%2Frelay-signer", f"{RES}/{PACKAGE}:1.2.3:relay-signer",
        ], "other")
        res, out, cmds, st = self.run_upload(dest_path="release/latest", files=siblings, listed=sorted(siblings))
        self.assertEqual((res.returncode, out.get("status"), cmds), (0, "uploaded", ["list", "upload"]))
        self.assertEqual(st["files"][KEY], "payload-v1")
        retry, out, cmds, _ = self.run_upload(dest_path="release/latest", files=st["files"])
        self.assertEqual((retry.returncode, out.get("status"), cmds), (0, "exists", ["list", "download"]))

    def test_special_chars_and_path_normalization(self):
        key = f"{RES}/{PACKAGE}:1.2.3%2Bb1:release%2Fa%2Bb%5Ec%2Fbin%2B1%5E2"
        unescaped = f"{RES}/{PACKAGE}:1.2.3+b1:release/a+b^c/bin+1^2"
        up, out, _, st = self.run_upload(filename="bin+1^2", version="v1.2.3+b1", dest_path="release/a+b^c", listed=[unescaped])
        self.assertEqual((up.returncode, out.get("status")), (0, "uploaded"))
        self.assertIn(key, st["files"])
        re_up, out, cmds, _ = self.run_upload(filename="bin+1^2", version="v1.2.3+b1", dest_path="release/a+b^c", files=st["files"])
        self.assertEqual((re_up.returncode, out.get("status"), cmds), (0, "exists", ["list", "download"]))

        for raw, norm in [("release//latest/", "release/latest"), ("./release/latest/", "release/latest"),
                          ("/release/./latest/.", "release/latest"), ("release/v1..2/", "release/v1..2"),
                          (".", ""), ("./", ""), ("/", "")]:
            with self.subTest(dest_path=raw):
                up, out, _, st = self.run_upload(dest_path=raw)
                self.assertEqual((up.returncode, out.get("status"), st["calls"][1][1].get("destination-path", "")), (0, "uploaded", norm))
                re_up, out, cmds, _ = self.run_upload(dest_path=raw, files=st["files"])
                self.assertEqual((re_up.returncode, out.get("status"), cmds), (0, "exists", ["list", "download"]))

        for bad in ("..", "../release", "release/../latest", "release/.."):
            with self.subTest(bad_path=bad):
                res, _, cmds, _ = self.run_upload(dest_path=bad)
                self.assertEqual((res.returncode != 0, "::error::" in res.stdout, cmds), (True, True, []))

    def test_files_list_errors(self):
        for err in ("ERROR: (gcloud.artifacts.files.list) NOT_FOUND: Requested entity was not found.",
                    "ERROR: (gcloud.artifacts.files.list) Not Found: Requested entity was not found."):
            with self.subTest(not_found=err):
                res, out, cmds, st = self.run_upload(version="v2.0.0", list_error=err)
                self.assertEqual((res.returncode, out.get("status"), cmds), (0, "uploaded", ["list", "upload"]))
                self.assertNotIn("destination-path", st["calls"][1][1])

        for err in ("ERROR: (gcloud.artifacts.files.list) PERMISSION_DENIED: denied",
                    "ERROR: (gcloud.artifacts.files.list) Forbidden: Permission denied",
                    "ERROR: (gcloud.artifacts.files.list) UNAUTHENTICATED: bad token",
                    "ERROR: (gcloud.artifacts.files.list) UNAVAILABLE: 503",
                    "ERROR: (gcloud.artifacts.files.list) unrecognized arguments: --bogus"):
            for dry_run in ("false", "true"):
                with self.subTest(err=err, dry_run=dry_run):
                    res, out, cmds, _ = self.run_upload(dest_path="release/latest", dry_run=dry_run, list_error=err)
                    self.assertEqual((res.returncode != 0, err in res.stderr, out, cmds), (True, True, {}, ["list"]))

    def test_dry_run(self):
        for label, files, rc, status, want_cmds in [
            ("absent", {}, 0, "dry-run", ["list"]),
            ("identical", {KEY: "payload-v1"}, 0, "exists", ["list", "download"]),
            ("mismatch", {KEY: "other"}, 1, None, ["list", "download"]),
        ]:
            with self.subTest(case=label):
                res, out, cmds, _ = self.run_upload(dest_path="release/latest", dry_run="true", files=files)
                self.assertEqual((res.returncode, out.get("status"), cmds), (rc, status, want_cmds))


if __name__ == "__main__":
    unittest.main()
