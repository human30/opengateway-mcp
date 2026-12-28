"""The parts Antigravity reads: plugin.json, mcp_config.json and the skill."""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
import unittest

from fake_gateway import KEY, Gateway
from stdio_client import ROOT, Client

sys.path.insert(0, os.path.join(ROOT, "scripts"))
from opengateway_mcp import __version__, api, tools

# From https://antigravity.google/schemas/v1/plugin.json, which allows no other field.
FIELDS = {
    "$schema", "name", "displayName", "description", "version", "disabled", "logo",
    "suggestedPrompts", "skills", "author", "homepage", "repository", "license", "keywords",
    "extensions",
}  # fmt: skip


def load(name):
    with open(os.path.join(ROOT, name), encoding="utf-8") as handle:
        return handle.read()


class PluginTest(unittest.TestCase):
    def test_manifest(self):
        manifest = json.loads(load("plugin.json"))
        self.assertLessEqual(set(manifest), FIELDS)
        self.assertRegex(manifest["name"], r"^[a-z0-9]+(-[a-z0-9]+)*$")
        self.assertEqual(manifest["version"], __version__)
        self.assertLessEqual(len(manifest["suggestedPrompts"]), 3)
        self.assertTrue(120 <= len(manifest["description"]) <= 160, len(manifest["description"]))

    def test_hosted_worker_has_the_same_version_and_chat_default(self):
        model = api.Settings({}).chat_model
        worker = load("worker/src/index.js")
        self.assertIn(f'const VERSION = "{__version__}";', worker)
        self.assertIn(f'chat: "{model}",', worker)
        self.assertIn(f"Default {model}. ", load("worker/src/tools.js"))

    def test_server_entry(self):
        config = json.loads(load("mcp_config.json"))
        self.assertEqual(list(config), ["mcpServers"])
        (entry,) = config["mcpServers"].values()
        script = entry["args"][0].replace("${PLUGIN_ROOT}", ROOT)
        self.assertTrue(os.path.isfile(script))
        names = {variable["name"] for variable in entry["variables"]}
        self.assertEqual(set(re.findall(r"\$\{(\w+)\}", json.dumps(entry["env"]))), names)
        self.assertFalse({"PLUGIN_ROOT", "PLUGIN_DATA"} & set(entry["env"]))

    def test_starts_the_way_antigravity_starts_it(self):
        """From a read-only copy, with the variables of mcp_config.json filled in."""
        folder = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, True)
        plugin, data = os.path.join(folder, "plugin"), os.path.join(folder, "data")
        shutil.copytree(
            os.path.join(ROOT, "scripts"),
            os.path.join(plugin, "scripts"),
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        for path, _, _ in os.walk(plugin):
            os.chmod(path, 0o555)
            self.addCleanup(os.chmod, path, 0o755)
        (entry,) = json.loads(load("mcp_config.json"))["mcpServers"].values()
        values = {"PLUGIN_ROOT": plugin, "OPENGATEWAY_API_KEY": KEY}
        fill = lambda text: re.sub(r"\$\{(\w+)\}", lambda m: values[m[1]], text)  # noqa: E731
        gateway = Gateway()
        self.addCleanup(gateway.close)
        env = {name: fill(value) for name, value in entry["env"].items()}
        env.update(PLUGIN_ROOT=plugin, PLUGIN_DATA=data, OPENGATEWAY_BASE_URL=gateway.url)
        client = Client(env, server=fill(entry["args"][0]))
        self.addCleanup(client.close)
        self.assertEqual(client.said("opengateway_credits")["balance"], 12.34)
        saved = client.said("opengateway_text_to_speech", {"text": "hi"})["saved_to"]
        self.assertTrue(saved.startswith(data))
        self.assertFalse([d for d, _, _ in os.walk(plugin) if "__pycache__" in d])

    def test_skill(self):
        for folder in os.listdir(os.path.join(ROOT, "skills")):
            head = load(f"skills/{folder}/SKILL.md").split("---")[1]
            fields = dict(line.split(": ", 1) for line in head.strip().splitlines())
            self.assertEqual(fields["name"], folder)
            self.assertTrue(1 <= len(fields["description"]) <= 1024)

    def test_documents_name_only_real_tools(self):
        box = tools.Toolbox(api.Api(api.Settings({})))
        listing = tools.build(box)
        real = {tool.name for tool in listing}
        self.assertEqual(len(real), 12)
        for name in ("README.md", "skills/opengateway/SKILL.md"):
            named = set(re.findall(r"`(opengateway_[a-z_]+)`", load(name)))
            self.assertEqual(named, real, name)


if __name__ == "__main__":
    unittest.main()
