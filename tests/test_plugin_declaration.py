"""Check the real Hermes installer sees no Python package declaration."""
import importlib.util
import os
from pathlib import Path
import sys
import unittest


class PluginDeclarationTests(unittest.TestCase):
    def test_real_hermes_plugin_declaration_has_no_package_or_python_gate(self):
        source = Path(os.environ.get('HERMES_AGENT_SOURCE', Path.home() / '.hermes' / 'hermes-agent')).expanduser().resolve()
        module_path = source / 'pm' / 'plugin_declarations.py'
        if not module_path.is_file():
            self.skipTest('Hermes plugin declaration source unavailable')
        sys.path.insert(0, str(source))
        try:
            spec = importlib.util.spec_from_file_location('_imark_real_plugin_declarations', module_path)
            module = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = module
            try:
                spec.loader.exec_module(module)
                declaration = module.read_python_declaration(Path(__file__).resolve().parents[1])
            finally:
                del sys.modules[spec.name]
        finally:
            sys.path.remove(str(source))
        self.assertFalse(declaration.installs_packages)
        self.assertIsNone(declaration.requires_python)
