"""Signing configuration: precedence rules, config file, recipe parsing."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from macpackager import builder  # noqa: E402
from macpackager.config import (Config, SigningSettings, load_config,  # noqa: E402
                                resolve_signing_identity, save_config)
from macpackager.project import load_project  # noqa: E402
from macpackager.util import PackagingError  # noqa: E402

GLOBAL_ID = "Developer ID Installer: Contoso Ltd (TEAM123456)"
OTHER_ID = "Developer ID Installer: Other Ltd (OTHER12345)"


def cfg(default: bool, identity=GLOBAL_ID) -> Config:
    return Config(signing=SigningSettings(identity=identity, sign_by_default=default))


class PrecedenceTest(unittest.TestCase):
    def test_default_on(self):
        self.assertEqual(resolve_signing_identity(cfg(True), None, None), GLOBAL_ID)
        self.assertIsNone(resolve_signing_identity(cfg(True), False, None))           # recipe opt-out
        self.assertIsNone(resolve_signing_identity(cfg(True), None, None, False))     # --no-sign

    def test_default_off(self):
        self.assertIsNone(resolve_signing_identity(cfg(False), None, None))
        self.assertEqual(resolve_signing_identity(cfg(False), True, None), GLOBAL_ID)  # recipe opt-in
        self.assertEqual(resolve_signing_identity(cfg(False), None, None, True), GLOBAL_ID)  # --sign

    def test_cli_beats_recipe(self):
        self.assertIsNone(resolve_signing_identity(cfg(False), True, None, False))
        self.assertEqual(resolve_signing_identity(cfg(True), False, None, True), GLOBAL_ID)

    def test_recipe_identity(self):
        # A recipe identity overrides the global one and implies enabled.
        self.assertEqual(resolve_signing_identity(cfg(False), None, OTHER_ID), OTHER_ID)
        self.assertEqual(resolve_signing_identity(cfg(True), None, OTHER_ID), OTHER_ID)
        self.assertIsNone(resolve_signing_identity(cfg(True), False, OTHER_ID))

    def test_enabled_without_identity_fails(self):
        with self.assertRaises(PackagingError):
            resolve_signing_identity(cfg(False, identity=None), True, None)


class ConfigFileTest(unittest.TestCase):
    def test_round_trip_and_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sub" / "config.yaml"
            self.assertFalse(load_config(path).signing.sign_by_default)
            save_config(cfg(True), path)
            loaded = load_config(path)
            self.assertEqual(loaded.signing.identity, GLOBAL_ID)
            self.assertTrue(loaded.signing.sign_by_default)

    def test_projects_dir(self):
        from macpackager.config import normalize_projects_dir, resolve_projects_dir
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp).resolve()
            synced, path = tmp / "OneDrive - Contoso" / "Packaging", tmp / "config.yaml"
            synced.mkdir(parents=True)
            (tmp / "link").symlink_to(synced)
            (tmp / "file").write_text("")

            self.assertIsNone(normalize_projects_dir("  "))                  # empty = back to the default
            self.assertEqual(normalize_projects_dir(f" {synced} "), str(synced))
            self.assertEqual(normalize_projects_dir(str(tmp / "link")), str(tmp / "link"))   # kept as typed
            for bad in ("projects", str(tmp / "missing"), str(tmp / "file")):
                with self.assertRaises(PackagingError, msg=bad):
                    normalize_projects_dir(bad)

            c = cfg(True)
            save_config(c, path)
            self.assertNotIn("projects_dir", path.read_text())
            c.projects_dir = str(tmp / "link")
            save_config(c, path)
            loaded = load_config(path)
            self.assertEqual(loaded.projects_dir, str(tmp / "link"))
            self.assertEqual(loaded.signing.identity, GLOBAL_ID)             # the rest is kept

            # --projects-dir > MACPKG_PROJECTS_DIR > config file > ./projects
            env = {"MACPKG_PROJECTS_DIR": str(tmp / "env")}
            self.assertEqual(resolve_projects_dir(loaded, tmp / "flag", env), (tmp / "flag", "flag"))
            self.assertEqual(resolve_projects_dir(loaded, None, env), (tmp / "env", "env"))
            self.assertEqual(resolve_projects_dir(loaded, None, {}), (synced, "config"))      # symlink resolved
            self.assertEqual(resolve_projects_dir(Config(), None, {"MACPKG_PROJECTS_DIR": " "}),
                             ((Path.cwd() / "projects").resolve(), "default"))

    def test_intune_section(self):
        from macpackager.config import IntuneSettings, resolve_intune, validate_intune
        client = "11111111-2222-3333-4444-555555555555"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yaml"
            c = cfg(True)
            save_config(c, path)
            self.assertNotIn("intune", path.read_text())            # nothing set: no empty section
            c.intune = IntuneSettings("contoso.onmicrosoft.com", client, "device_code")
            save_config(c, path)
            loaded = load_config(path)
            self.assertEqual(loaded.intune, c.intune)
            self.assertEqual(loaded.signing.identity, GLOBAL_ID)    # the rest is kept
            self.assertNotIn("secret", path.read_text().lower())

        conn = resolve_intune(loaded, env={})
        self.assertEqual((conn.tenant_id, conn.client_id, conn.sign_in, conn.client_secret, conn.configured),
                         ("contoso.onmicrosoft.com", client, "device_code", None, True))
        self.assertEqual(conn.env, {"tenant_id": False, "client_id": False, "sign_in": False})
        conn = resolve_intune(loaded, env={"MACPKG_TENANT_ID": "fabrikam.com", "MACPKG_CLIENT_SECRET": "x",
                                           "MACPKG_SIGN_IN": " browser "})
        self.assertEqual((conn.tenant_id, conn.client_id, conn.sign_in, conn.client_secret),
                         ("fabrikam.com", client, "browser", "x"))
        self.assertEqual(conn.env, {"tenant_id": True, "client_id": False, "sign_in": True})
        empty = resolve_intune(Config(), env={"MACPKG_TENANT_ID": ""})
        self.assertEqual((empty.configured, empty.sign_in), (False, "browser"))
        with self.assertRaises(PackagingError):
            resolve_intune(Config(intune=IntuneSettings(sign_in="popup")), env={})

        validate_intune(IntuneSettings())                           # all optional
        validate_intune(IntuneSettings("11111111-2222-3333-4444-555555555555", client, "browser"))
        for bad in (IntuneSettings(tenant_id="https://contoso.com/x"), IntuneSettings(client_id="my-app"),
                    IntuneSettings(sign_in="popup")):
            with self.assertRaises(PackagingError):
                validate_intune(bad)


class RecipeTest(unittest.TestCase):
    def _recipe(self, body: str):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = Path(tmp.name) / "recipe.yaml"
        p.write_text("name: X\nsource: /tmp/x.pkg\nidentifier: com.example.x\n" + body)
        return load_project(p)

    def test_signing_keys(self):
        self.assertIsNone(self._recipe("").signing_enabled)
        self.assertFalse(self._recipe("signing:\n  enabled: false\n").signing_enabled)
        p = self._recipe(f"signing:\n  enabled: true\n  identity: \"{OTHER_ID}\"\n")
        self.assertTrue(p.signing_enabled)
        self.assertEqual(p.signing_identity, OTHER_ID)
        with self.assertRaises(PackagingError):
            self._recipe("signing:\n  enabled: yes please\n")


class IdentityCheckTest(unittest.TestCase):
    def test_missing_identity_fails_before_build(self):
        with mock.patch.object(builder, "installer_identities", return_value=[GLOBAL_ID]):
            builder.check_identity(GLOBAL_ID)
            builder.check_identity("Contoso Ltd")  # partial common name, as productbuild accepts
            builder.check_identity("A" * 40)       # SHA-1 hash
            with self.assertRaises(PackagingError):
                builder.check_identity(OTHER_ID)


if __name__ == "__main__":
    unittest.main()
