from types import SimpleNamespace
from pathlib import Path
from fastapi import FastAPI
from fastapi.testclient import TestClient
from app.order_web import mount_orders
from app.security import SecretBox


def test_tracking_is_removed_even_when_old_settings_enabled_it(tmp_path,monkeypatch):
    import app.order_web as web
    from app.order_store import OrderStore
    monkeypatch.setenv('BRIDGE_DEVELOPMENT','1')
    profiles=[];closed=[]
    class Browser:
        def __init__(self,profile,*args,**kwargs):profiles.append(Path(profile).name)
        def close(self):closed.append(True)
    monkeypatch.setattr(web,'TikTokBrowser',Browser)
    core=SimpleNamespace(settings=SimpleNamespace(data_dir=tmp_path),secrets=SecretBox.from_file(tmp_path/'key'),
        get_credentials=lambda _:dict(shop_domain='test.myshopify.com'))
    saved=OrderStore(tmp_path/'orders.db',core.secrets)
    saved.configure(tracking_enabled=True,tracking_verified=True,weights={'12345':500},carriers={'Royal Mail':'Royal Mail'})
    app=FastAPI();store=mount_orders(app,core,lambda _:None)
    assert profiles==['tiktok-browser']
    with TestClient(app) as client:
        page=client.get('/orders').text
        assert '/orders/tracking' not in page and 'id="carriers"' not in page
        assert '/orders/desktop/vnc.html' in page and 'Import TikTok orders now' in page
        assert client.get('/orders/tracking').status_code==404
        assert client.get('/orders/tracking/status').status_code==404
        headers={'x-order-csrf':app.state.order_csrf}
        assert client.post('/orders/settings',headers=headers,json={
            'shop_id':'12345','shop_name':'Graffidoodle','target_shop':'test.myshopify.com',
            'weights':{'12345':500},'enabled':False}).status_code==200
        assert store.settings()['carriers']=={'Royal Mail':'Royal Mail'}
        for route in ['settings','browser/start','pilot']:
            assert client.post('/orders/tracking/'+route,json={},headers=headers).status_code==404
        assert not any(r.path.startswith('/orders/tracking') for r in app.routes)
    assert closed==[True]
    assert store.settings()['tracking_enabled'] is False
    assert store.settings()['weights']=={'12345':500}


def test_only_import_desktop_is_started():
    root=Path(__file__).resolve().parents[2]
    script=(root/'run.sh').read_text(encoding='utf-8')
    assert 'start_desktop :99 5900 6080' in script
    assert 'start_desktop :100' not in script
    assert 'tiktok-tracking-browser' not in (root/'prepare-browser-profile.sh').read_text(encoding='utf-8')
