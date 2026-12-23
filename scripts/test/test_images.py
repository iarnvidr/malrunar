"""Tests of the content hashes and of the pull request planning (standard library only).

  python3 -m unittest discover -s scripts/test

They run on copies of this checkout in temporary directories, so they check the real recipes: a
root pin bump must not change an image whose Dockerfile does not declare that pin.
"""
import json
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import changed_images as ci  # noqa: E402
import malrunar_image as mi  # noqa: E402

IGNORE = shutil.ignore_patterns(".git", "__pycache__", "node_modules")
# Images that use no root pin at all, or only the one named in the test.
NO_ROOT_PINS = ("media-bridge", "work-browser", "session-kit", "node", "tail-browser-mcp", "thunderbird", "thunderbird-mcp", "msteams-mcp", "teams-service", "rusty-teams", "console-apps", "mcp-gateway", "az-mcp-forwarder", "teams-call", "call-guest-tools", "paseo-runtime", "agent-dev-base")


def edit_pin(root, key, value):
    path = root / "pins.env"
    text = path.read_text()
    new, count = re.subn(rf"^{key}=.*$", f"{key}={value}", text, flags=re.MULTILINE)
    assert count == 1, key
    path.write_text(new)


class CopyCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.base = self.tmp / "base"
        self.head = self.tmp / "head"
        shutil.copytree(mi.ROOT, self.base, ignore=IGNORE)
        shutil.copytree(mi.ROOT, self.head, ignore=IGNORE)

    def hashes(self, root):
        return {image: mi.image_hash(image, root=root) for image in mi.IMAGES}

    def differing(self):
        before, after = self.hashes(self.base), self.hashes(self.head)
        return {image for image in mi.IMAGES if before[image] != after[image]}


class PinScopeTest(CopyCase):
    def test_apt_snapshot_bump_republishes_only_images_that_use_it(self):
        edit_pin(self.head, "APT_SNAPSHOT", "20991231T000000Z")
        changed = self.differing()
        for image in NO_ROOT_PINS:
            self.assertNotIn(image, changed, f"{image} does not use APT_SNAPSHOT but its hash changed")
        for image in ("desktop-base", "obs-runtime", "obs-control", "guacamole-tunnel", "office-convert"):
            self.assertIn(image, changed, f"{image} installs packages from the snapshot")
        # guacd has its own GUACD_APT_SNAPSHOT (empty = live archive) so that it and a consumer's package layer, which must carry
        # the very same libfreerdp versions, always share one apt source; the shared date does not move it.
        self.assertNotIn("guacd", changed)
        self.assertEqual(set(ci.republished_images(self.base, self.head)), changed)

    def test_base_image_bump_does_not_touch_scripts_only_components(self):
        edit_pin(self.head, "UBUNTU_IMAGE", "ubuntu:26.04@sha256:" + "0" * 64)
        changed = self.differing()
        self.assertTrue({"media-bridge", "work-browser", "node", "tail-browser-mcp", "msteams-mcp", "teams-service", "rusty-teams", "console-apps", "mcp-gateway", "az-mcp-forwarder", "call-guest-tools"}.isdisjoint(changed))
        self.assertIn("desktop-base", changed)
        self.assertIn("obs-runtime", changed)  # through its parent

    def test_own_pins_still_count(self):
        pins = self.head / "node" / "pins.env"
        pins.write_text(pins.read_text().replace("NODE_VERSION=", "NODE_VERSION=9"))
        self.assertEqual(self.differing(), {"node"})

    def test_recipe_changes_count(self):
        readme = self.head / "media-bridge" / "README.md"
        readme.write_text(readme.read_text() + "\nmore\n")
        self.assertEqual(self.differing(), {"media-bridge"})

    def test_test_directory_does_not_change_the_hash(self):
        (self.head / "work-browser" / "test" / "extra.sh").write_text("#!/bin/sh\n")
        self.assertEqual(self.differing(), set())

    def test_legacy_hash_is_the_unscoped_one(self):
        edit_pin(self.head, "APT_SNAPSHOT", "20991231T000000Z")
        old = mi.image_hash("media-bridge", root=self.base, scoped=False)
        new = mi.image_hash("media-bridge", root=self.head, scoped=False)
        self.assertNotEqual(old, new)
        self.assertEqual(mi.image_hash("media-bridge", root=self.base), mi.image_hash("media-bridge", root=self.head))

    def test_declared_args(self):
        self.assertEqual(mi.declared_args("media-bridge", self.base), set())
        self.assertEqual(mi.declared_args("node", self.base), {"FETCH_IMAGE", "NODE_VERSION", "NODE_SHA256"})
        self.assertIn("APT_SNAPSHOT", mi.declared_args("desktop-base", self.base))

    def test_scoped_pins_passed_to_the_build(self):
        pins = mi.merged_pins("media-bridge", self.base)
        self.assertEqual(set(pins), {"VERSION"})
        self.assertIn("UBUNTU_IMAGE", mi.merged_pins("media-bridge", self.base, scoped=False))


class PlanTest(CopyCase):
    def run_plan(self, paths):
        return ci.changed_images(self.base, self.head, paths)

    def test_nothing_changed(self):
        self.assertEqual(self.run_plan([]), [])

    def test_test_only_change_retests_that_image(self):
        (self.head / "node" / "test" / "x").write_text("x")
        # the components that are tested with node are retested with it (malrunar_image.TESTED_WITH)
        self.assertEqual(self.run_plan(["node/test/x"]), ["node", "thunderbird-mcp", "msteams-mcp", "teams-service", "teams-call"])

    def test_components_follow_desktop_base(self):
        (self.head / "desktop-base" / "share" / "new").write_text("x")
        changed = self.run_plan(["desktop-base/share/new"])
        self.assertEqual(set(changed), {"desktop-base", "obs-runtime", "obs-control", "media-bridge", "work-browser", "session-kit", "thunderbird", "thunderbird-mcp", "msteams-mcp", "teams-service", "rusty-teams"})
        self.assertNotIn("node", changed)
        self.assertNotIn("guacd", changed)

    def test_pin_bump_retests_only_what_it_changes(self):
        edit_pin(self.head, "APT_SNAPSHOT", "20991231T000000Z")
        changed = set(self.run_plan(["pins.env"]))
        self.assertNotIn("tail-browser-mcp", changed)
        self.assertNotIn("node", changed)
        self.assertNotIn("guacd", changed)  # see GUACD_APT_SNAPSHOT

    def test_new_image_is_changed(self):
        shutil.rmtree(self.base / "work-browser")
        self.assertIn("work-browser", self.run_plan(["work-browser/Dockerfile"]))

    def test_build_infrastructure_change_rebuilds_everything(self):
        self.assertEqual(self.run_plan(["scripts/build.sh"]), list(mi.IMAGES))
        self.assertEqual(self.run_plan([".github/workflows/pr.yml"]), list(mi.IMAGES))
        self.assertEqual(self.run_plan(["scripts/image_candidate.py"]), list(mi.IMAGES))
        self.assertEqual(self.run_plan(["scripts/load_tested_images.py"]), list(mi.IMAGES))
        self.assertEqual(self.run_plan([".github/workflows/quickstart.yml"]), list(mi.IMAGES))
        self.assertEqual(self.run_plan(["examples/quickstart/test/build-images.sh"]), list(mi.IMAGES))
        self.assertEqual(self.run_plan([".github/workflows/publish.yml"]), list(mi.IMAGES))
        self.assertEqual(ci.changed_images(None, self.head, []), list(mi.IMAGES))

    def test_plan_outputs(self):
        out = ci.plan(["node", "work-browser", "obs-runtime"])
        self.assertEqual(json.loads(out["groups"]), ["node teams-call", "desktop-base obs-runtime obs-control"])
        self.assertEqual((out["work_browser"], out["media_bridge"], out["obs_control_e2e"]), ("true", "false", "true"))
        none = ci.plan([])
        self.assertEqual(json.loads(none["groups"]), [])
        self.assertEqual({none["work_browser"], none["media_bridge"], none["obs_control_e2e"]}, {"false"})

    def test_levels_keep_only_their_jobs(self):
        images = ["obs-control", "media-bridge", "node"]
        unit = ci.plan(images, "unit")
        self.assertEqual(json.loads(unit["groups"]), [])
        self.assertEqual({v for k, v in unit.items() if k not in ("images", "groups", "requested")}, {"false"})
        smoke = ci.plan(images, "smoke")
        self.assertEqual((smoke["media_bridge"], smoke["obs_control_e2e"]), ("true", "false"))
        self.assertEqual(json.loads(smoke["groups"]), ["node teams-call", "desktop-base obs-runtime obs-control"])
        e2e = ci.plan(images, "e2e")
        self.assertEqual((e2e["media_bridge"], e2e["obs_control_e2e"]), ("false", "true"))
        self.assertEqual(json.loads(e2e["groups"]), [])
        self.assertEqual(ci.plan(images, "all"), ci.plan(images))
        with self.assertRaises(ValueError):
            ci.plan(images, "everything")

    def test_every_image_is_in_a_build_group_or_has_a_job(self):
        grouped = {image for group in ci.BUILD_GROUPS for image in group}
        has_job = {"media-bridge", "work-browser", "session-kit", "thunderbird", "thunderbird-mcp", "msteams-mcp", "teams-service", "rusty-teams"}
        self.assertEqual(grouped | has_job, set(mi.IMAGES))
        self.assertFalse(grouped & has_job)

    def test_unchanged_parents_are_dependencies_not_requested_checks(self):
        out = ci.plan(["obs-control"])
        self.assertEqual(json.loads(out["groups"]), ["desktop-base obs-runtime obs-control"])
        self.assertEqual(out["requested"], "obs-control")
        changed_parent = ci.plan(["desktop-base", "obs-runtime", "obs-control"])
        self.assertEqual(set(changed_parent["requested"].split()), {"desktop-base", "obs-runtime", "obs-control"})


class RepositoryTest(unittest.TestCase):
    """The registry of images, the workflows and the image directories agree."""

    def test_publish_foundation_chain_and_matrix_cover_every_image(self):
        text = (mi.ROOT / ".github/workflows/publish.yml").read_text()
        listed = re.search(r"image: \[([^\]]*)\]", text).group(1).replace(" ", "").split(",")
        foundation_match = re.search(r"for image in ([a-z-]+(?: [a-z-]+)*); do", text)
        self.assertIsNotNone(foundation_match)
        foundation = foundation_match.group(1).split()
        self.assertEqual(set(listed) | set(foundation), set(mi.IMAGES))
        self.assertFalse(set(listed) & set(foundation))
        self.assertIn("needs: publish-foundation", text)
        for image, parent in mi.IMAGES.items():
            if parent:
                self.assertLess(foundation.index(parent), foundation.index(image))

    def test_weekly_bump_uses_repository_scoped_app_for_pr_trigger(self):
        text = (mi.ROOT / ".github/workflows/weekly.yml").read_text()
        self.assertIn("actions/create-github-app-token@64ab729a6294000f5aa4a4bc0b73d1f32bc45510", text)
        self.assertIn("repositories: malrunar", text)
        self.assertIn("permission-contents: write", text)
        self.assertIn("permission-pull-requests: write", text)
        self.assertIn("CI_APP_ID", text)
        self.assertIn("CI_APP_PRIVATE_KEY", text)

    def test_weekly_app_preflight_only_mints_token_and_reads_repo_metadata(self):
        text = (mi.ROOT / ".github/workflows/weekly.yml").read_text()
        self.assertIn("preflight_only:", text)
        self.assertIn("default: false", text)
        self.assertIn("if: ${{ inputs.preflight_only == true }}", text)
        self.assertIn("gh api repos/iarnvidr/malrunar --jq .full_name", text)
        self.assertIn("test \"$GITHUB_REPOSITORY\" = iarnvidr/malrunar", text)
        steps = text.split("\n      - ")
        for marker in (
            "uses: actions/checkout@",
            "python3 -I scripts/bump_pins.py",
            "run: python3 -I scripts/bump_agent_runtimes.py",
            "name: Open or update the pull request",
        ):
            step = next(part for part in steps if marker in part)
            self.assertIn("if: ${{ inputs.preflight_only != true }}", step)

    def test_nightly_agents_do_not_rebuild_every_base_image_daily(self):
        text = (mi.ROOT / ".github/workflows/weekly.yml").read_text()
        self.assertIn("cron: '43 3 * * *'", text)
        self.assertIn('"$(date -u +%u)" != 1', text)
        self.assertIn("python3 -I scripts/bump_agent_runtimes.py", text)
        self.assertIn("gh pr list --repo", text)
        self.assertIn("Existing pin-update PR awaits review", text)

    def test_nightly_preview_images_are_smoked_before_promotion(self):
        text = (mi.ROOT / ".github/workflows/nightly-agent-images.yml").read_text()
        self.assertIn("cron: '13 4 * * *'", text)
        self.assertIn("if: github.ref == 'refs/heads/main'", text)
        self.assertIn("image: [paseo-runtime, agent-dev-base]", text)
        self.assertIn("python3 -I scripts/bump_agent_runtimes.py", text)
        self.assertIn("--sbom=true --provenance=mode=max", text)
        self.assertIn("packages: write", text)
        self.assertLess(text.index('docker pull "$image@$digest"'),
                        text.index('scripts/smoke.sh "$IMAGE" "$image@$digest"'))
        self.assertLess(text.index('scripts/smoke.sh "$IMAGE" "$image@$digest"'),
                        text.index('cosign sign "$image@$digest"'))
        self.assertLess(text.index('cosign verify "$image@$digest"'),
                        text.index('docker buildx imagetools create --tag "$nightly"'))
        self.assertNotIn("trusted_rebuild", text)

    def test_candidate_oci_export_has_one_explicit_image_name(self):
        text = (mi.ROOT / "scripts/build.sh").read_text()
        export = text.split('if [ "$candidate" = true ]; then', 1)[1].split("\nelse", 1)[0]
        self.assertIn("name=malrunar/$image:h-$hash", export)
        self.assertNotIn('"${tag_args[@]}"', export)
        self.assertEqual(export.count("docker buildx build"), 1)
        self.assertIn('type=oci,dest=$archive', export)
        self.assertLess(export.index("reuse-canonical"), export.index("docker buildx build"))
        self.assertIn('--output "$archive"', export)
        self.assertIn("skopeo copy --override-os linux --override-arch amd64", export)
        self.assertIn('"oci-archive:$MALRUNAR_CANDIDATE_DIR/$image.oci.tar:h-$hash"', export)
        self.assertIn('"docker-daemon:malrunar/$image:h-$hash"', export)
        self.assertNotIn("docker-archive:", export)

    def test_main_publisher_validates_accepted_candidate_before_cache_reuse(self):
        text = (mi.ROOT / ".github/workflows/publish.yml").read_text()
        self.assertIn('if [ "$GITHUB_EVENT_NAME" != push ]; then continue; fi', text)
        self.assertIn("echo \"existing_digest=$digest\" >> \"$GITHUB_OUTPUT\"", text)
        self.assertIn("image_candidate.py retrieve", text)
        self.assertIn("--existing-digest", text)
        self.assertIn("Upload accepted image mapping", text)

    def test_pr_plan_records_even_an_empty_docs_only_selection(self):
        text = (mi.ROOT / ".github/workflows/pr.yml").read_text()
        self.assertIn("MALRUNAR_PLAN_IMAGES: ${{ steps.plan.outputs.images }}", text)
        self.assertIn("image_candidate.py record-plan", text)
        self.assertIn("name: malrunar-image-plan-${{ github.run_id }}-${{ github.run_attempt }}", text)
        self.assertIn("if-no-files-found: error", text)

    def test_pr_image_consumers_load_exact_tested_dependency_artifacts(self):
        text = (mi.ROOT / ".github/workflows/pr.yml").read_text()
        for target in ("desktop-base", "desktop-base work-browser", "desktop-base node", "node thunderbird",
                       "desktop-base node work-browser", "desktop-base node msteams-mcp"):
            self.assertIn(f"scripts/load_tested_images.py --root \"$GITHUB_WORKSPACE\" --targets {target}", text)
        self.assertIn("Load the exact desktop-base tested by this PR", text)
        self.assertIn("Load exact tested session-kit dependencies", text)
        self.assertIn("Load exact tested teams-service dependencies", text)
        self.assertIn("if: github.event_name == 'workflow_dispatch'", text)

    def test_e2e_and_quickstart_consume_loaded_images_without_pr_build_fallbacks(self):
        text = (mi.ROOT / ".github/workflows/pr.yml").read_text()
        quickstart = (mi.ROOT / ".github/workflows/quickstart.yml").read_text()
        reference_helper = (mi.ROOT / "examples/quickstart/test/build-images.sh").read_text()
        e2e = text.split("  obs-control-e2e:\n", 1)[1].split("  image-release-gate:\n", 1)[0]
        self.assertIn("scripts/load_tested_images.py", e2e)
        self.assertIn("--targets obs-control media-bridge", e2e)
        self.assertNotIn("scripts/build.sh obs-control", e2e.split("Prepare images for manual end-to-end run", 1)[0])
        self.assertIn("image_candidate.py wait-pr-run", quickstart)
        self.assertIn("scripts/load_tested_images.py", quickstart)
        self.assertNotIn("scripts/build.sh", quickstart)
        self.assertIn(".local_reference", reference_helper)
        self.assertNotIn("scripts/build.sh", reference_helper)
        self.assertNotIn("workflow_run:", quickstart)

    def test_media_bridge_consumer_uses_private_runtime_dir(self):
        text = (mi.ROOT / "media-bridge/test/consumer/bridge-test.sh").read_text()
        self.assertIn('XDG_RUNTIME_DIR="$work/runtime"', text)
        self.assertIn('mkdir -m 700 "$XDG_RUNTIME_DIR"', text)
        self.assertNotIn('XDG_RUNTIME_DIR="/run/user/$(id -u)"', text)

    def test_every_image_has_its_files(self):
        for image in mi.IMAGES:
            self.assertTrue((mi.ROOT / image / "Dockerfile").is_file(), image)
            self.assertIn("VERSION", mi.merged_pins(image), image)
            smoke = mi.ROOT / image / "test" / "smoke.sh"
            self.assertTrue(smoke.is_file() and smoke.stat().st_mode & 0o111, f"{image}/test/smoke.sh must be executable")

    def test_images_declare_the_pins_they_receive(self):
        root_pins = set(mi.parse_pins(mi.ROOT / "pins.env"))
        for image in mi.IMAGES:
            own = set(mi.parse_pins(mi.ROOT / image / "pins.env"))
            self.assertFalse(own & root_pins, image)


if __name__ == "__main__":
    unittest.main()
