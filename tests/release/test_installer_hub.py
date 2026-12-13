"""Native releases collect qualified installers and their download indexes."""
from contextlib import nullcontext
import importlib.util
import io
import json
from pathlib import Path
import sys
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts/release'))
from hosted import export
from artifacts import digest_file
from components import inventory, load_catalog
from connect_payload import INSTALLERS, MANAGED
from desktop_downloads import CONNECT_PATH, INDEX
from installer_hub import installer_index, download_notes

spec = importlib.util.spec_from_file_location('hub_github_release', ROOT / 'scripts/release/github-release.py')
github = importlib.util.module_from_spec(spec)
spec.loader.exec_module(github)


class InstallerHubTests(unittest.TestCase):
    def setUp(self):
        self.catalog = load_catalog(ROOT)
        self.suite_version = self.catalog['suite']['version']
        self.suite_tag = 'suite/v' + self.suite_version

    def inputs(self, root, version):
        records = []
        for role in ('desktop', 'client', 'server'):
            for target in ('linux-x86_64-gnu', 'macos-arm64', 'windows-x86_64-msvc'):
                extension = '.exe' if target.startswith('windows') else '' if role == 'server' else '.deb' if target.startswith('linux') else '.dmg'
                package = root / f'{role}-{target}-setup{extension}'
                package.write_bytes(f'fixture {role} {target}'.encode())
                proof = {'schemaVersion': 1, 'kind': 'suite-application-qualification', 'role': role,
                         'version': version, 'target': target, 'build': 'a' * 40, 'sequence': 3,
                         'packageSha256': digest_file(package), 'passed': True,
                         'checks': {'nativeInstall': True, 'ownership': True, 'recovery': True, 'uninstallPreservesData': True}}
                evidence = root / 'proof.json'
                evidence.write_text(json.dumps(proof))
                records.append(export(package, root / 'inputs' / role / target, role=role,
                                      version=proof['version'], target=target, revision=proof['build'],
                                      sequence=3, qualification=evidence))
        return records

    def test_collects_nine_exact_installers_with_complete_download_table(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            records = self.inputs(root, self.suite_version)
            github.native_exports(root / 'inputs', root / 'out', self.suite_tag, 'a' * 40)
            index = json.loads((root / 'out/INSTALLERS.json').read_text())
            self.assertEqual(len(index['installers']), 9)
            for item in index['installers']:
                self.assertEqual(digest_file(root / 'out' / item['filename']), item['sha256'])
            self.assertEqual(len((root / 'out/INSTALLERS-SHA256SUMS').read_text().splitlines()), 9)
            composition = json.loads((root / 'out/composition.json').read_text())
            self.assertEqual(len(composition['components']), 9)
            notes = download_notes(installer_index(records, self.suite_tag))
            self.assertEqual(notes.count('https://github.com/'), 9)
            for title in ('Aixand Suite', 'Aixand Client', 'Aixand Server'):
                self.assertIn(title, notes)
            with self.assertRaisesRegex(ValueError, 'all nine'):
                installer_index(records[:-1], self.suite_tag)
            with self.assertRaisesRegex(ValueError, 'all nine'):
                installer_index(records[:-1] + records[:1], self.suite_tag)

    def test_missing_role_cannot_publish_incomplete_suite_hub(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.inputs(root, self.suite_version)
            with self.assertRaisesRegex(ValueError, 'all nine'):
                github.native_exports(root / 'inputs/desktop', root / 'out', self.suite_tag, 'a' * 40)

    def test_individual_client_release_stays_separate(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            version = inventory(ROOT, self.catalog)['desktop']['version']
            self.inputs(root, version)
            github.native_exports(root / 'inputs/client', root / 'out', 'client/v' + version, 'a' * 40)
            self.assertFalse((root / 'out/INSTALLERS.json').exists())
            self.assertEqual(len(json.loads((root / 'out/composition.json').read_text())['components']), 3)

    def test_linux_desktop_release_binds_exact_deb_and_companions(self):
        versions = inventory(ROOT, self.catalog)
        version = versions['desktop']['version']
        connect_version = versions['connect']['version']
        tag = 'desktop/v' + version
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            records = self.inputs(root, version)
            linux = root / 'inputs/desktop/linux-x86_64-gnu'
            installer = next(record for record in records if record['role'] == 'desktop' and record['target'] == 'linux-x86_64-gnu')
            package = linux / installer['package']['filename']
            proof_file, = linux.glob('*-qualification.json')
            proof = json.loads(proof_file.read_text())
            companions = self.managed_companions(connect_version)

            def data_tar(files):
                stream = io.BytesIO()
                with tarfile.open(fileobj=stream, mode='w') as archive:
                    for name, data in files.items():
                        member = tarfile.TarInfo('./' + CONNECT_PATH + name)
                        member.size = len(data)
                        archive.addfile(member, io.BytesIO(data))
                stream.seek(0)
                return nullcontext(SimpleNamespace(stdout=stream, wait=lambda: 0))

            marker = {INSTALLERS: json.dumps(list(companions)).encode()}
            with patch('desktop_downloads.subprocess.Popen', return_value=data_tar({**companions, **marker})) as read_package:
                github.native_exports(linux, root / 'out', tag, 'a' * 40)
                argv, = read_package.call_args.args
                self.assertEqual(argv[:2], ['dpkg-deb', '--fsys-tarfile'])
                self.assertEqual(digest_file(root / 'out' / package.name), installer['package']['sha256'])
            index = json.loads((root / 'out' / INDEX).read_text())
            notes = (root / 'out/RELEASE-NOTES.md').read_text()
            self.assertIn('Desktop for Linux', notes)
            self.assertIn('Aixand Connect companions', notes)
            self.assertEqual(index['desktop']['filename'], package.name)
            self.assertEqual({row['filename'] for row in index['companions']}, set(companions))
            for row in index['companions']:
                asset = root / 'out' / row['filename']
                self.assertEqual(asset.read_bytes(), companions[row['filename']])
                self.assertEqual(digest_file(asset), row['sha256'])
            self.assertFalse((root / 'out/INSTALLERS.json').exists())

            with self.assertRaisesRegex(ValueError, 'one qualified Linux'):
                github.native_exports(linux.parent, root / 'wrong-target', tag, 'a' * 40)
            with patch('desktop_downloads.subprocess.Popen') as read_package:
                original = package.read_bytes()
                package.write_bytes(original + b'tampered')
                with self.assertRaisesRegex(ValueError, 'qualification must match'):
                    github.native_exports(linux, root / 'wrong-checksum', tag, 'a' * 40)
                package.write_bytes(original)
                proof_file.write_text(json.dumps({**proof, 'checks': {**proof['checks'], 'recovery': False}}))
                with self.assertRaisesRegex(ValueError, 'qualification must match'):
                    github.native_exports(linux, root / 'wrong-proof', tag, 'a' * 40)
                read_package.assert_not_called()
                proof_file.write_text(json.dumps(proof))
            with patch('desktop_downloads.subprocess.Popen', return_value=data_tar(marker)):
                with self.assertRaisesRegex(ValueError, 'all three managed Connect installers'):
                    github.native_exports(linux, root / 'missing-archives', tag, 'a' * 40)
            wrong_version = self.managed_companions('0.0.0')
            with patch('desktop_downloads.subprocess.Popen', return_value=data_tar({**wrong_version, **marker})):
                with self.assertRaisesRegex(ValueError, 'version or target differs'):
                    github.native_exports(linux, root / 'wrong-companion-version', tag, 'a' * 40)
            for failed in ('wrong-target', 'wrong-checksum', 'wrong-proof', 'missing-archives', 'wrong-companion-version'):
                self.assertFalse((root / failed).exists())

    @staticmethod
    def managed_companions(version):
        files = {}
        for name, (platform, arch) in MANAGED.items():
            stream = io.BytesIO()
            directory = name.removesuffix('.tar.gz').removesuffix('.zip')
            metadata = json.dumps({'connect': version, 'platform': platform, 'arch': arch, 'installer': 1}).encode()
            if name.endswith('.zip'):
                with zipfile.ZipFile(stream, 'w') as archive:
                    archive.writestr(directory + '/runtime.json', metadata)
            else:
                with tarfile.open(fileobj=stream, mode='w:gz') as archive:
                    member = tarfile.TarInfo(directory + '/runtime.json')
                    member.size = len(metadata)
                    archive.addfile(member, io.BytesIO(metadata))
            files[name] = stream.getvalue()
        return files


if __name__ == '__main__':
    unittest.main()
