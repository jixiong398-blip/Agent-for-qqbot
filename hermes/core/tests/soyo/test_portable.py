# SPDX-License-Identifier: MIT
"""Prebuilt path and integrity checks, without running dependencies or services."""
from pathlib import Path
import hashlib,json,os
import pytest
from soyo.app import portable


@pytest.mark.parametrize('name', ['../outside','/outside','C:/outside','a\\b','a/../b',''])
def test_prebuilt_manifest_cannot_escape_package(tmp_path,name):
    with pytest.raises(ValueError):portable.relative(tmp_path,name)


def test_modified_prebuilt_bytes_are_refused_before_any_install(tmp_path):
    file=tmp_path/'fixture';file.write_bytes(b'original')
    manifest={'schema':1,'platform':'windows-x64' if os.name=='nt' else 'linux-x64','files':{'fixture':hashlib.sha256(file.read_bytes()).hexdigest()}}
    (tmp_path/'portable-manifest.json').write_text(json.dumps(manifest))
    portable.manifest(tmp_path)
    file.write_bytes(b'modified')
    with pytest.raises(ValueError,match='modified'):portable.manifest(tmp_path)


def test_prebuilt_install_checks_fork_source_and_sdk_before_selection(monkeypatch):
    spec = portable.metadata()['runtime']
    monkeypatch.setattr(portable, 'source_fingerprint', lambda: 'fixture')
    patch = dict(package=portable.PI_AI_PACKAGE, version=spec['pi_ai_version'], copies=3)
    value = dict(dsh_version=spec['dsh_version'], upstream_commit=spec['inline_commit'], node_version='v24.22.3',
                 package_manager=spec['package_manager'], upstream_lock_sha256=spec['upstream_lock_sha256'],
                 source_fingerprint='fixture', native_compat_patch_id=portable.PI_AI_PATCH_ID, native_compat_patches=[patch])
    portable.check_runtime(value)
    for key in value.keys() - {'node_version'}:
        with pytest.raises(ValueError, match='mismatch'):
            portable.check_runtime({**value, key: 'stale'})
    for version in ('v24.22.2', 'v25.10.0', 'v26.13.0', 'v26.13.1-rc.0', None):
        with pytest.raises(ValueError, match='Node.js'):
            portable.check_runtime({**value, 'node_version': version})
    for version in ('v24.22.3', 'v26.13.1', 'v27.0.0'):
        portable.check_runtime({**value, 'node_version': version})
    for changed in ({'copies': 0}, {'version': '1.1.0'}, {'package': 'different'}):
        with pytest.raises(ValueError, match='SDK'):
            portable.check_runtime({**value, 'native_compat_patches': [{**patch, **changed}]})


def test_only_declared_optional_macos_link_may_be_absent_on_windows_linux(tmp_path, monkeypatch):
    import sys
    from soyo.platform import directory_link, remove_directory_link
    if sys.platform not in {'win32', 'linux'}:
        pytest.skip('platform-specific deployment')
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[4] / 'extras/scripts'))
    from build_portable import ClosureExport
    modules = tmp_path / 'runtime/node_modules'
    scope = modules / '.pnpm/pkg/node_modules/@deepseek-ai'
    owner = scope / 'dsh-cua-mcp'
    owner.mkdir(parents=True)
    target = tmp_path / 'runtime/absent'
    link = scope / 'dsh-cua-macos'
    target.mkdir(); directory_link(target, link); target.rmdir()
    try:
        manifest = owner / 'package.json'
        data = {'name': '@deepseek-ai/dsh-cua-mcp'}
        manifest.write_text(json.dumps(data))
        exporter = ClosureExport(modules, tmp_path / 'bundle', tmp_path / 'runtime')
        with pytest.raises(ValueError, match='Undeclared'):
            exporter.export()
        data['optionalDependencies'] = {'@deepseek-ai/dsh-cua-macos': 'workspace:*'}
        manifest.write_text(json.dumps(data))
        assert exporter.export() == []
        other = scope / 'dsh-required'
        target.mkdir(); directory_link(target, other); target.rmdir()
        try:
            with pytest.raises(ValueError, match='Missing native dependency'):
                exporter.export()
        finally:
            remove_directory_link(other)
    finally:
        remove_directory_link(link)


@pytest.mark.parametrize('prefix', [b'C:\\Users\\fixture\\build\\upstream\\', b'/home/fixture/build/upstream/'])
def test_prebuilt_normalizes_only_generated_region_comments(prefix,monkeypatch):
    import importlib.util
    root=Path(__file__).resolve().parents[4];monkeypatch.syspath_prepend(str(root/'extras/scripts'))
    spec=importlib.util.spec_from_file_location('portable_builder_fixture',root/'extras/scripts/build_portable.py')
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    code=b'const path = "'+prefix+b'unchanged";\n'
    notice=b'// Copyright retained.\n'
    data=notice+b'\t//#region \\0dsh-css:'+prefix+b'packages/a.css.mjs\n'+code
    result=module.normalize_build_regions(data)
    assert result==notice+b'\t//#region \\0dsh-css:dsh-source/packages/a.css.mjs\n'+code


def test_prebuilt_omits_nonportable_pip_launchers_but_keeps_libraries(tmp_path, monkeypatch):
    import sys
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[4] / 'extras/scripts'))
    from build_portable import omit_target_launchers
    site = tmp_path / 'site-packages'
    scripts = site / 'bin'; scripts.mkdir(parents=True)
    record = site / 'sample.dist-info/RECORD'; record.parent.mkdir()
    library = site / 'sample.py'; library.write_text('value = 2')
    kept = 'sample.py,,9\nsample.dist-info/RECORD,,\n'
    record.write_text('../../bin/cli.exe,,10\n../../bin/cli,,8\n' + kept)
    for name in ('cli', 'cli.exe', 'untracked'):
        (scripts / name).write_bytes(b'#!fixture-build-interpreter')
    original = record.read_bytes()
    with pytest.raises(ValueError, match='unrecorded'):
        omit_target_launchers(site)
    assert record.read_bytes() == original and len(list(scripts.iterdir())) == 3
    (scripts / 'untracked').unlink()
    omit_target_launchers(site)
    omit_target_launchers(site)
    assert not scripts.exists() and record.read_text() == kept and library.read_text() == 'value = 2'


def test_source_package_keeps_local_imports_of_shipped_javascript_tests(monkeypatch):
    import importlib.util
    import re
    root = Path(__file__).resolve().parents[4]
    spec = importlib.util.spec_from_file_location('source_package_fixture', root/'extras/scripts/package_source.py')
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    tests = root/'hermes/core/tests/soyo'
    missing = []
    for file in tests.glob('*.test.mjs'):
        name = file.relative_to(root).as_posix()
        if not module.allowed(name):
            continue
        for local in re.findall(r"(?:from\s*|import\s*)['\"](\./[^'\"]+)['\"]", file.read_text(encoding='utf-8')):
            target = (file.parent/local).resolve()
            relative = target.relative_to(root).as_posix()
            if not target.is_file() or not module.allowed(relative):
                missing.append((name, relative))
    assert not missing, f'Shipped tests have missing source package dependencies: {missing}'
    for script in ['retry_cognition_batch.py', 'bangear_sync.py', 'sync_bandori.py']:
        path = 'hermes/core/scripts/' + script
        assert (root / path).is_file() and module.allowed(path)
    for private in ['bandori_sync.py', 'qq_gateway_watchdog.py', 'repair_action_catalog.mjs', 'tailscale_loopback_proxy.mjs']:
        assert not module.allowed('hermes/core/scripts/' + private)


def test_prebuilt_keeps_napcat_original_license_and_reviewed_source_notices(tmp_path, monkeypatch):
    import importlib.util
    root = Path(__file__).resolve().parents[4]
    monkeypatch.syspath_prepend(str(root/'extras/scripts'))
    spec = importlib.util.spec_from_file_location('portable_notices_fixture', root/'extras/scripts/build_portable.py')
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    name = 'third_party/NAPCAT-LICENSE.txt'
    assert module.allowed(name)
    assert (root/name).read_text(encoding='utf-8').startswith('Limited Redistribution License for NapCat\n')
    source = tmp_path/'inputs'; source.mkdir()
    (source/'sources').mkdir()
    (source/'sources/exact-source.tar.gz').write_bytes(b'fixture source archive')
    destination = tmp_path/'licenses'; destination.mkdir()
    module.copy_additional_notices(source, destination)
    assert (destination/'sources/exact-source.tar.gz').read_bytes() == b'fixture source archive'
    with pytest.raises(ValueError, match='replace an original'):
        module.copy_additional_notices(source, destination)


def test_prebuilt_refuses_runtime_caches_as_additional_notices(tmp_path, monkeypatch):
    import importlib.util
    root = Path(__file__).resolve().parents[4]
    monkeypatch.syspath_prepend(str(root/'extras/scripts'))
    spec = importlib.util.spec_from_file_location('portable_bad_notices_fixture', root/'extras/scripts/build_portable.py')
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    source = tmp_path/'inputs'; source.mkdir()
    (source/'private.pyc').write_bytes(b'not a notice')
    with pytest.raises(ValueError, match='not a source notice'):
        module.copy_additional_notices(source, tmp_path/'licenses')


def test_posix_entrypoints_keep_lf_in_source_and_both_packagers():
    root = Path(__file__).resolve().parents[4]
    for name in ['install.sh', 'start.sh', 'configure.sh', 'stop.sh', 'update.sh']:
        data = (root/name).read_bytes()
        assert data.startswith(b'#!/usr/bin/env sh\n'), name
        assert b'\r' not in data, name
    assert '*.sh text eol=lf' in (root/'.gitattributes').read_text(encoding='utf-8')
    for name in ['package_source.py', 'build_portable.py']:
        source = (root/'extras/scripts'/name).read_text(encoding='utf-8')
        assert "replace(b'\\r\\n', b'\\n')" in source, name
