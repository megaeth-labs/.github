"""Drive release-upload-artifact's "Upload" step, extracted from action.yml,
against a fake gcloud that enforces Artifact Registry generic resource-name
escaping and immutability."""

import base64
import hashlib
import json
import os
import pathlib
import subprocess
import tempfile
import unittest

import yaml

ACTION_DIR = pathlib.Path(__file__).resolve().parent
ACTION_YML = ACTION_DIR / "action.yml"

PROJECT = "my-project"
LOCATION = "asia-northeast1"
REPOSITORY = "my-repo"
PACKAGE = "my-pkg"

FAKE_GCLOUD = r'''#!/usr/bin/env python3
import base64, json, os, pathlib, sys

state_path = pathlib.Path(os.environ["GCLOUD_STATE"])
state = json.loads(state_path.read_text())
args = sys.argv[1:]


def save():
    state_path.write_text(json.dumps(state))


def parse_flags(rest):
    flags = {}
    i = 0
    while i < len(rest):
        arg = rest[i]
        if not arg.startswith("--"):
            sys.exit(f"unexpected positional arg: {arg!r} in {args}")
        if "=" in arg:
            k, v = arg[2:].split("=", 1)
            flags[k] = v
            i += 1
        else:
            if i + 1 >= len(rest):
                sys.exit(f"missing value for {arg!r} in {args}")
            flags[arg[2:]] = rest[i + 1]
            i += 2
    return flags


def escape_file_id(file_id):
    # Exact parity with googlecloudsdk.command_lib.artifacts.file_util.EscapeFileNameFromIDs
    return (
        file_id.replace("/", "%2F")
        .replace("+", "%2B")
        .replace("^", "%5E")
    )


def resource_name(flags, rel):
    file_id = f"{flags['package']}:{flags['version']}:{rel}"
    return (
        f"projects/{flags['project']}/locations/{flags['location']}"
        f"/repositories/{flags['repository']}/files/{escape_file_id(file_id)}"
    )


if args[:3] == ["artifacts", "files", "list"]:
    flags = parse_flags(args[3:])
    state["calls"].append({"cmd": "files-list", "flags": flags})
    save()
    if state.get("list_error"):
        sys.stderr.write("ERROR: NOT_FOUND: package or version does not exist\n")
        sys.exit(1)
    assert flags.get("format") == "value(name)", flags
    names = state.get("listed_names")
    if names is None:
        names = sorted(state["files"])
    for name in names:
        print(name)
elif args[:3] == ["artifacts", "generic", "download"]:
    flags = parse_flags(args[3:])
    state["calls"].append({"cmd": "generic-download", "flags": flags})
    save()
    res = resource_name(flags, flags["name"])
    if res not in state["files"]:
        sys.stderr.write(f"ERROR: NOT_FOUND: {res}\n")
        sys.exit(1)
    dest = pathlib.Path(flags["destination"])
    assert dest.is_dir(), dest
    # Mirrors surface/artifacts/generic/download.py: writes to destination/basename(name)
    out_file = dest / os.path.basename(flags["name"])
    out_file.write_bytes(base64.b64decode(state["files"][res]))
elif args[:3] == ["artifacts", "generic", "upload"]:
    flags = parse_flags(args[3:])
    state["calls"].append({"cmd": "generic-upload", "flags": flags})
    source = pathlib.Path(flags["source"])
    # Mirrors surface/artifacts/generic/upload.py:uploadArtifact
    rel = source.name
    if flags.get("destination-path"):
        rel = os.path.join(os.path.normpath(flags["destination-path"]), rel).replace(os.sep, "/")
    res = resource_name(flags, rel)
    if res in state["files"]:
        save()
        sys.stderr.write(f"ERROR: (gcloud.artifacts.generic.upload) ALREADY_EXISTS: {res} (HTTP 409)\n")
        sys.exit(1)
    state["files"][res] = base64.b64encode(source.read_bytes()).decode()
    save()
else:
    sys.exit(f"unexpected gcloud command: {args}")
'''


def escape_file_id(file_id: str) -> str:
    return file_id.replace("/", "%2F").replace("+", "%2B").replace("^", "%5E")


def gar_resource(
    rel: str,
    *,
    project: str = PROJECT,
    location: str = LOCATION,
    repository: str = REPOSITORY,
    package: str = PACKAGE,
    version: str = "1.2.3",
) -> str:
    fid = escape_file_id(f"{package}:{version}:{rel}")
    return f"projects/{project}/locations/{location}/repositories/{repository}/files/{fid}"


def upload_script() -> str:
    action = yaml.safe_load(ACTION_YML.read_text())
    [step] = [s for s in action["runs"]["steps"] if s.get("name") == "Upload"]
    assert step.get("shell") == "bash", step
    return step["run"]


class ReleaseUploadArtifactGARTests(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="upload-artifact-test-"))
        self.addCleanup(subprocess.run, ["rm", "-rf", str(self.tmp)], check=True)
        self.script = self.tmp / "upload.sh"
        self.script.write_text(upload_script())
        self.state_path = self.tmp / "gcloud-state.json"
        self.output_path = self.tmp / "github-output"
        self.run_tmp = self.tmp / "run-tmp"
        self.run_tmp.mkdir()
        self.artifacts_dir = self.tmp / "artifacts"
        self.artifacts_dir.mkdir()

        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        fake_gcloud = bin_dir / "gcloud"
        fake_gcloud.write_text(FAKE_GCLOUD)
        fake_gcloud.chmod(0o755)

        self.base_env = {
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "TMPDIR": str(self.run_tmp),
            "GCLOUD_STATE": str(self.state_path),
            "GITHUB_OUTPUT": str(self.output_path),
        }
        self.init_state()

    def init_state(self, files=None, listed_names=None, list_error=False):
        encoded = {
            name: base64.b64encode(data).decode()
            for name, data in (files or {}).items()
        }
        doc = {"files": encoded, "calls": [], "list_error": list_error}
        if listed_names is not None:
            doc["listed_names"] = listed_names
        self.state_path.write_text(json.dumps(doc))

    def read_state(self):
        return json.loads(self.state_path.read_text())

    def read_outputs(self) -> dict[str, str]:
        outputs = {}
        for line in self.output_path.read_text().splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                outputs[key] = value
        return outputs

    def make_file(self, filename: str, data: bytes) -> tuple[pathlib.Path, str]:
        path = self.artifacts_dir / filename
        path.write_bytes(data)
        return path, hashlib.sha256(data).hexdigest()

    def run_upload(
        self,
        file_path: pathlib.Path,
        sha: str,
        *,
        version: str = "1.2.3",
        dest_path: str = "",
        dry_run: str = "false",
        package: str = PACKAGE,
    ) -> subprocess.CompletedProcess:
        self.output_path.write_text("")
        env = {
            **self.base_env,
            "FILE": str(file_path),
            "KIND": "artifact-registry",
            "DRY_RUN": dry_run,
            "SHA": sha,
            "PROJECT": PROJECT,
            "LOCATION": LOCATION,
            "REPOSITORY": REPOSITORY,
            "PACKAGE": package,
            "VERSION": version,
            "DEST_PATH": dest_path,
            "BUCKET": "",
            "OBJECT": "",
        }
        return subprocess.run(
            ["bash", str(self.script)],
            text=True,
            capture_output=True,
            env=env,
        )

    def test_existing_file_with_path_matching_sha_skips_upload(self):
        payload = b"release binary payload v1"
        file_path, sha = self.make_file("my-binary", payload)
        existing_res = gar_resource("release/latest/my-binary", version="1.2.3")
        self.init_state(files={existing_res: payload})

        for dest_path in ("release/latest", "release/latest/"):
            with self.subTest(dest_path=dest_path):
                self.init_state(files={existing_res: payload})
                result = self.run_upload(file_path, sha, version="v1.2.3", dest_path=dest_path)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                outputs = self.read_outputs()
                self.assertEqual(outputs["status"], "exists")
                self.assertEqual(
                    outputs["uri"],
                    f"https://{LOCATION}-generic.pkg.dev/{PROJECT}/{REPOSITORY}/{PACKAGE}/1.2.3/release/latest/my-binary",
                )
                self.assertIn("already holds an identical file", result.stdout)
                calls = self.read_state()["calls"]
                self.assertEqual([c["cmd"] for c in calls], ["files-list", "generic-download"])
                self.assertEqual(calls[0]["flags"]["version"], "1.2.3")
                self.assertEqual(calls[1]["flags"]["version"], "1.2.3")
                self.assertEqual(calls[1]["flags"]["name"], "release/latest/my-binary")

    def test_existing_file_without_path_matching_sha_skips_upload(self):
        payload = b"root level binary payload"
        file_path, sha = self.make_file("my-binary", payload)
        existing_res = gar_resource("my-binary", version="1.2.3")
        self.init_state(files={existing_res: payload})

        result = self.run_upload(file_path, sha, version="1.2.3", dest_path="")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        outputs = self.read_outputs()
        self.assertEqual(outputs["status"], "exists")
        self.assertEqual(
            outputs["uri"],
            f"https://{LOCATION}-generic.pkg.dev/{PROJECT}/{REPOSITORY}/{PACKAGE}/1.2.3/my-binary",
        )
        calls = self.read_state()["calls"]
        self.assertEqual([c["cmd"] for c in calls], ["files-list", "generic-download"])
        self.assertEqual(calls[1]["flags"]["name"], "my-binary")

    def test_existing_file_with_path_different_sha_fails_loudly(self):
        remote_payload = b"already published immutable bytes"
        local_payload = b"rebuilt different bytes"
        file_path, local_sha = self.make_file("my-binary", local_payload)
        remote_sha = hashlib.sha256(remote_payload).hexdigest()
        existing_res = gar_resource("release/latest/my-binary", version="1.2.3")
        self.init_state(files={existing_res: remote_payload})

        result = self.run_upload(file_path, local_sha, version="v1.2.3", dest_path="release/latest")
        self.assertNotEqual(result.returncode, 0, "must refuse to overwrite differing artifact")
        self.assertIn("::error::", result.stdout)
        self.assertIn("already exists with a DIFFERENT file", result.stdout)
        self.assertIn(remote_sha, result.stdout)
        self.assertIn(local_sha, result.stdout)
        self.assertEqual(self.read_outputs(), {})
        state = self.read_state()
        self.assertEqual([c["cmd"] for c in state["calls"]], ["files-list", "generic-download"])
        self.assertEqual(base64.b64decode(state["files"][existing_res]), remote_payload)

    def test_non_matching_siblings_do_not_false_match_and_upload_proceeds(self):
        payload = b"new artifact bytes"
        file_path, sha = self.make_file("my-binary", payload)
        siblings = {
            gar_resource("release/latest/my-binary.sha256", version="1.2.3"): b"checksum",
            gar_resource("extra/release/latest/my-binary", version="1.2.3"): b"nested",
            gar_resource("release/latest/my-binary", package="other-pkg", version="1.2.3"): b"other-pkg",
            gar_resource("release/latest/my-binary", version="1.2.4"): b"other-ver",
            gar_resource("my-binary", version="1.2.3"): b"root-file",
        }
        self.init_state(files=siblings, listed_names=sorted(siblings))

        result = self.run_upload(file_path, sha, version="v1.2.3", dest_path="release/latest")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        outputs = self.read_outputs()
        self.assertEqual(outputs["status"], "uploaded")
        state = self.read_state()
        self.assertEqual([c["cmd"] for c in state["calls"]], ["files-list", "generic-upload"])
        self.assertEqual(state["calls"][1]["flags"]["destination-path"], "release/latest")
        self.assertEqual(state["calls"][1]["flags"]["version"], "1.2.3")
        uploaded_res = gar_resource("release/latest/my-binary", version="1.2.3")
        self.assertEqual(base64.b64decode(state["files"][uploaded_res]), payload)

        # Retrying the same upload now sees the uploaded file and skips idempotently.
        self.init_state(files={uploaded_res: payload, **siblings})
        retry = self.run_upload(file_path, sha, version="v1.2.3", dest_path="release/latest")
        self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
        self.assertEqual(self.read_outputs()["status"], "exists")
        self.assertEqual([c["cmd"] for c in self.read_state()["calls"]], ["files-list", "generic-download"])

    def test_first_upload_when_files_list_errors_and_without_path(self):
        payload = b"initial version payload"
        file_path, sha = self.make_file("my-binary", payload)
        self.init_state(files={}, list_error=True)

        result = self.run_upload(file_path, sha, version="v2.0.0", dest_path="")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.read_outputs()["status"], "uploaded")
        state = self.read_state()
        self.assertEqual([c["cmd"] for c in state["calls"]], ["files-list", "generic-upload"])
        self.assertNotIn("destination-path", state["calls"][1]["flags"])
        self.assertEqual(state["calls"][1]["flags"]["version"], "2.0.0")
        self.assertIn(gar_resource("my-binary", version="2.0.0"), state["files"])

    def test_special_characters_escaping_parity_with_gcloud(self):
        payload = b"special char binary"
        file_path, sha = self.make_file("my+bin^1", payload)
        version = "1.2.3+build.1"
        dest_path = "release/a+b^c"
        rel = f"{dest_path}/my+bin^1"
        escaped_res = gar_resource(rel, version=version)
        self.assertTrue(
            escaped_res.endswith(
                f"/files/{PACKAGE}:1.2.3%2Bbuild.1:release%2Fa%2Bb%5Ec%2Fmy%2Bbin%5E1"
            ),
            escaped_res,
        )

        # Matching escaped resource skips idempotently.
        self.init_state(files={escaped_res: payload})
        result = self.run_upload(file_path, sha, version=f"v{version}", dest_path=dest_path)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.read_outputs()["status"], "exists")
        self.assertEqual([c["cmd"] for c in self.read_state()["calls"]], ["files-list", "generic-download"])

        # An unescaped listing entry must not falsely match.
        unescaped_listing = (
            f"projects/{PROJECT}/locations/{LOCATION}/repositories/{REPOSITORY}"
            f"/files/{PACKAGE}:{version}:{rel}"
        )
        self.init_state(files={}, listed_names=[unescaped_listing])
        upload = self.run_upload(file_path, sha, version=f"v{version}", dest_path=dest_path)
        self.assertEqual(upload.returncode, 0, upload.stdout + upload.stderr)
        self.assertEqual(self.read_outputs()["status"], "uploaded")
        self.assertIn(escaped_res, self.read_state()["files"])

        # Same escaped resource with different bytes still fails loudly.
        self.init_state(files={escaped_res: b"different bytes"})
        conflict = self.run_upload(file_path, sha, version=f"v{version}", dest_path=dest_path)
        self.assertNotEqual(conflict.returncode, 0)
        self.assertIn("already exists with a DIFFERENT file", conflict.stdout)
        self.assertEqual([c["cmd"] for c in self.read_state()["calls"]], ["files-list", "generic-download"])

    def test_dry_run_behavior(self):
        payload = b"dry run artifact"
        file_path, sha = self.make_file("my-binary", payload)
        res = gar_resource("release/latest/my-binary", version="1.2.3")

        # Absent file: reports dry-run and performs neither download nor upload.
        self.init_state(files={})
        absent = self.run_upload(file_path, sha, version="v1.2.3", dest_path="release/latest", dry_run="true")
        self.assertEqual(absent.returncode, 0, absent.stdout + absent.stderr)
        outputs = self.read_outputs()
        self.assertEqual(outputs["status"], "dry-run")
        self.assertEqual(
            outputs["uri"],
            f"https://{LOCATION}-generic.pkg.dev/{PROJECT}/{REPOSITORY}/{PACKAGE}/1.2.3/release/latest/my-binary",
        )
        self.assertIn("dry run — would upload", absent.stdout)
        self.assertEqual([c["cmd"] for c in self.read_state()["calls"]], ["files-list"])

        # Existing identical file: reports exists and still never uploads.
        self.init_state(files={res: payload})
        present = self.run_upload(file_path, sha, version="v1.2.3", dest_path="release/latest", dry_run="true")
        self.assertEqual(present.returncode, 0, present.stdout + present.stderr)
        self.assertEqual(self.read_outputs()["status"], "exists")
        self.assertEqual([c["cmd"] for c in self.read_state()["calls"]], ["files-list", "generic-download"])

        # Existing differing file: fails loudly even on dry_run.
        self.init_state(files={res: b"other bytes"})
        mismatch = self.run_upload(file_path, sha, version="v1.2.3", dest_path="release/latest", dry_run="true")
        self.assertNotEqual(mismatch.returncode, 0)
        self.assertIn("already exists with a DIFFERENT file", mismatch.stdout)
        self.assertEqual([c["cmd"] for c in self.read_state()["calls"]], ["files-list", "generic-download"])


if __name__ == "__main__":
    unittest.main()
