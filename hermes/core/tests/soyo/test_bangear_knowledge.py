"""Generated gear notes must remain searchable after partial refreshes."""
import json
import sys

from scripts import bangear_sync
from soyo.knowledge import call


def test_partial_refresh_preserves_index_and_replaces_member_excerpt(tmp_path, monkeypatch):
    vault, mirror = tmp_path / 'vault', tmp_path / 'mirror'
    root = vault / 'bangear'
    root.mkdir(parents=True)
    (root / '_aliases.json').write_text('{"甲役": "测试译名"}', encoding='utf-8')
    model = 'Synth-01'

    def fetch(client, url):
        slug = url.rstrip('/').rsplit('/', 1)[-1]
        return (f'<title>{slug} · Bangear</title><details class="member" data-name="前任">'
                '<div class="member-notes"><p>吉他</p></div></details>'
                '<details class="member" data-name="演奏者"><div class="member-notes"><p>甲役 / 键盘</p></div>'
                '<figure class="photo"><figcaption><strong>' + '图' * 1200 + '</strong></figcaption></figure>'
                f'<table><tr><td>键盘</td><td>{model}</td><td></td></tr></table></details>')

    def refresh(slugs):
        monkeypatch.setattr(sys, 'argv', ['sync', '--root', str(root), '--mirror', str(mirror),
                                          '--only', slugs, '--delay', '0'])
        assert bangear_sync.main() == 0

    def search():
        return call({'knowledge_root': str(vault)}, {'action': 'knowledge_search',
                    'query': 'alpha 测试译名的键盘是什么型号？'}, authorized=True)['rows'][0]['excerpt']

    monkeypatch.setattr(bangear_sync, 'fetch', fetch)
    refresh('alpha,beta')
    assert model in search() and '前任' not in search()
    original = (root / 'bands/alpha.md').read_bytes()
    refresh('alpha')
    assert (root / 'bands/alpha.md').read_bytes() == original
    model = 'Synth-02'
    refresh('alpha')
    assert model in search() and 'Synth-01' not in search()
    for directory in (root, mirror):
        rows = json.loads((directory / '_sync.json').read_bytes())['bands']
        assert {row['slug'] for row in rows} == {'alpha', 'beta'}
        assert '(bands/beta.md)' in (directory / 'index.md').read_text(encoding='utf-8')
