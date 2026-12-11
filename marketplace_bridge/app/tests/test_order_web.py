import re
from types import SimpleNamespace
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from app.order_web import mount_orders
from app.security import SecretBox


def test_tracking_checks_fulfilled_shopify_orders_during_import_scan(tmp_path,monkeypatch):
    from threading import Event
    import app.order_web as web
    from app.order_store import OrderStore
    from app.tests.test_orders import sample

    monkeypatch.setenv('BRIDGE_DEVELOPMENT','1')
    monkeypatch.setattr(web,'TRACKING_POLL_SECONDS',0.02)
    scan_started,release_scan,tracking_sent,hidden_ready=Event(),Event(),Event(),Event()
    order=sample()
    shopify_id='gid://shopify/Order/123'
    domain='example.myshopify.com'
    expected={'carrier':'Royal Mail','number':'AB123456789GB'}

    class Browser:
        def __init__(self,profile,*args,display=None):
            self.profile=profile.name
            self.display=display

        def start(self): pass
        def close(self): pass

        def scan_cancelled_ids(self):return []
        def scan_ids(self):
            assert self.profile=='tiktok-browser'
            scan_started.set()
            assert release_scan.wait(5)
            return []

        def detail(self,source_id):
            assert self.profile=='tiktok-tracking-browser' and self.display==':100'
            assert source_id==order.order_id
            return order

        def submit_tracking(self,source_id,carrier,number,*,before_submit):
            assert scan_started.is_set() and not release_scan.is_set()
            assert source_id==order.order_id and {'carrier':carrier,'number':number}==expected
            before_submit()
            tracking_sent.set()
            return expected

    class Shopify:
        def __init__(self,*args): pass
        async def check_scopes(self,**kwargs): pass

        async def fulfilled_order_ids(self,ids):
            if hidden_ready.is_set() and shopify_id in ids:
                return {shopify_id}
            return set()

        async def tracking(self,id):
            assert id==shopify_id
            return {'shipments':[{'company':expected['carrier'],'number':expected['number'],'complete':True}]}

    monkeypatch.setattr(web,'TikTokBrowser',Browser)
    monkeypatch.setattr(web,'OrderShopify',Shopify)
    box=SecretBox.from_file(tmp_path/'key')
    core=SimpleNamespace(settings=SimpleNamespace(data_dir=tmp_path),secrets=box,
                         get_credentials=lambda _: {'shop_domain':domain})
    app=FastAPI()
    store=mount_orders(app,core,lambda _:None)
    store.configure(shop_id=order.shop_id,target_shop=domain,tracking_enabled=True,tracking_verified=True,
                    carriers={'Royal Mail':'Royal Mail'})
    store.record(order,'linked',shopify_id=shopify_id)
    headers={'x-order-csrf':app.state.order_csrf}
    with TestClient(app) as client:
        try:
            assert client.post('/orders/scan',headers=headers).status_code==200
            assert scan_started.wait(3)
            store.configure(results_hidden=True)
            hidden_ready.set()
            assert tracking_sent.wait(3)
        finally:
            release_scan.set()


def test_automatic_tracking_requires_verified_pilot(tmp_path,monkeypatch):
    from app.order_store import OrderStore

    monkeypatch.setenv('BRIDGE_DEVELOPMENT','1')
    box=SecretBox.from_file(tmp_path/'key')
    core=SimpleNamespace(settings=SimpleNamespace(data_dir=tmp_path),secrets=box)
    app=FastAPI(); mount_orders(app,core,lambda _:None)
    client=TestClient(app)
    headers={'x-order-csrf':app.state.order_csrf}
    store=OrderStore(tmp_path/'orders.db',box)
    path='/orders/tracking/settings'
    page=client.get('/orders/tracking',headers={'x-ingress-path':'/api/hassio_ingress/test'})
    assert page.status_code==200 and 'aria-current="page"' in page.text
    assert '/api/hassio_ingress/test/orders/tracking' in page.text
    assert 'Submit tracking for this order' in page.text
    assert 'Submit tracking for this order' not in client.get('/orders').text
    assert client.get('/orders/tracking/status').json()['enabled'] is False
    assert client.post(path,json={'enabled':True}).status_code==403
    assert client.post(path,headers=headers,json={'enabled':True}).status_code==400
    assert not store.settings()['tracking_enabled']
    store.configure(tracking_verified=True)
    assert client.post(path,headers=headers,json={'enabled':True}).status_code==200
    assert store.settings()['tracking_enabled']
    assert client.get('/orders/tracking/status').json()['enabled'] is True
    assert client.post(path,headers=headers,json={'enabled':False}).status_code==200
    assert not store.settings()['tracking_enabled']


def test_inline_weight_persists_without_disabling_automatic_import(tmp_path,monkeypatch):
    from app.order_store import OrderStore
    from app.tests.test_orders import sample

    monkeypatch.setenv('BRIDGE_DEVELOPMENT','1')
    box=SecretBox.from_file(tmp_path/'key')
    core=SimpleNamespace(settings=SimpleNamespace(data_dir=tmp_path),secrets=box)
    app=FastAPI(); mount_orders(app,core,lambda _:None)
    store=OrderStore(tmp_path/'orders.db',box)
    order=sample()
    sku=order.payload()['items'][0]['sku']
    store.configure(shop_id=order.shop_id,enabled=True,preview_verified=True,weights={'12345':90})
    store.record(order,'review','Item weight is missing')

    client=TestClient(app)
    page=client.get('/orders').text
    headers={'x-order-csrf':re.search(r'"csrf": "([^"]+)"',page)[1]}
    assert f'data-weight-sku="{sku}" value=""' in page
    weight={'shop_id':order.shop_id,'sku':sku,'grams':400}
    assert client.post('/orders/weights',json=weight).status_code==403
    assert client.post('/orders/weights',headers=headers,json={**weight,'grams':0}).status_code==400
    assert client.post('/orders/weights',headers=headers,json={**weight,'shop_id':'99999'}).status_code==409
    response=client.post('/orders/weights',headers=headers,json=weight)
    assert response.json()=={'weights':{'12345':90,sku:400}}
    assert f'data-weight-sku="{sku}" value="400"' in client.get('/orders').text
    config=store.settings()
    assert config['weights']=={'12345':90,sku:400}
    assert config['enabled'] and config['preview_verified']
    assert store.get(order.shop_id,order.order_id)['state']=='review'


def test_cancelled_browser_transfer_holds_the_shared_lock_until_worker_finishes(tmp_path,monkeypatch):
    import asyncio
    import threading
    import app.order_web as web
    import app.tiktok_listing_form as form
    from fastapi import HTTPException
    started=threading.Event(); finish=threading.Event()
    async def desktop(): return True
    def transfer(*args):
        started.set()
        assert finish.wait(3)
        return {'state':'needs_review'}
    monkeypatch.setattr(web,'desktop_ready',desktop)
    monkeypatch.setattr(form,'transfer_listing',transfer)
    core=SimpleNamespace(settings=SimpleNamespace(data_dir=tmp_path),secrets=SecretBox.from_file(tmp_path/'key'))
    app=FastAPI(); mount_orders(app,core,lambda _:None)
    async def scenario():
        task=asyncio.create_task(app.state.tiktok_fill_listing_browser({},tmp_path))
        assert await asyncio.to_thread(started.wait,3)
        task.cancel()
        await asyncio.sleep(0)
        try:
            assert app.state.tiktok_browser_lock.locked()
            with pytest.raises(HTTPException) as error:
                await app.state.tiktok_fill_listing_browser({},tmp_path)
            assert error.value.status_code==409
        finally: finish.set()
        with pytest.raises(asyncio.CancelledError): await task
        assert not app.state.tiktok_browser_lock.locked()
    asyncio.run(scenario())

@pytest.mark.parametrize('signed_out',[False,True])
def test_empty_queue_verifies_preview_but_signout_pauses_without_writes(tmp_path,monkeypatch,signed_out):
    import threading
    import app.order_web as web
    from app.order_models import SignInRequired
    monkeypatch.setenv('BRIDGE_DEVELOPMENT','1')
    finished=threading.Event()
    class Browser:
        def __init__(self,*_,**kwargs): pass
        def start(self): pass
        def close(self): pass
        def scan_cancelled_ids(self):return []
        def scan_ids(self):
            if signed_out: raise SignInRequired('TikTok sign-in expired; sign in again.')
            return []
    class Shopify:
        def __init__(self,*_): pass
        async def check_scopes(self,**_): pass
    original=web.OrderStore.configure
    def configure(self,**values):
        original(self,**values)
        if values.get('last_message','').startswith('Scan complete:') or values.get('latest_run',{}).get('state')=='failed':
            finished.set()
    monkeypatch.setattr(web,'TikTokBrowser',Browser)
    monkeypatch.setattr(web,'OrderShopify',Shopify)
    monkeypatch.setattr(web.OrderStore,'configure',configure)
    core=SimpleNamespace(settings=SimpleNamespace(data_dir=tmp_path),secrets=SecretBox.from_file(tmp_path/'key'),
                         get_credentials=lambda _:dict(shop_domain='test.myshopify.com'))
    app=FastAPI(); store=mount_orders(app,core,lambda _:None)
    store.configure(target_shop='test.myshopify.com',preview_verified=True)
    with TestClient(app) as client:
        csrf=re.search(r'"csrf": "([^"]+)"',client.get('/orders').text)[1]
        store.configure(enabled=True)
        assert client.post('/orders/scan',headers={'x-order-csrf':csrf}).status_code==200
        assert finished.wait(3)
        assert store.settings()['enabled'] is not signed_out
        assert store.settings().get('preview_verified',False) is not signed_out
        assert bool(store.settings().get('last_success_at')) is not signed_out
        run=store.settings()['latest_run']
        assert run['state']==('failed' if signed_out else 'completed')
        assert run['completed_at']
        assert run['counts']['imported']==0
        if signed_out: assert client.get('/orders/status').json()['next_scan_seconds'] is None
        assert store.list_orders()==[]

@pytest.mark.asyncio
@pytest.mark.parametrize('manual_finish',[None,30])
async def test_scheduler_refreshes_four_minutes_after_latest_check_leaving_one_minute(manual_finish):
    import asyncio
    from app.order_web import poll_orders
    events=[]; now=[0]; finished=[None]
    async def cycle():
        events.append(('check',now[0])); finished[0]=now[0]
        if len(events)>=3: raise asyncio.CancelledError
    async def refresh(): events.append(('refresh',now[0]))
    async def sleep(seconds):
        now[0]+=seconds
        if manual_finish is not None and now[0]>=manual_finish and finished[0]==0:
            finished[0]=manual_finish
    with pytest.raises(asyncio.CancelledError):
        await poll_orders(lambda:True,cycle,refresh,lambda:finished[0],sleep,lambda:now[0])
    shift=manual_finish or 0
    assert events==[('check',0),('refresh',240+shift),('check',300+shift)]

@pytest.mark.asyncio
async def test_desktop_check_requires_a_real_rfb_banner():
    import asyncio
    from app.order_web import desktop_ready
    async def rfb(reader,writer):
        writer.write(b'RFB 003.008\n'); await writer.drain()
        writer.close(); await writer.wait_closed()
    async with await asyncio.start_server(rfb,'127.0.0.1',0) as server:
        assert await desktop_ready(server.sockets[0].getsockname()[1])
    assert not await desktop_ready(server.sockets[0].getsockname()[1] if server.sockets else 1)

@pytest.fixture
def workspace(tmp_path,monkeypatch):
    monkeypatch.delenv('BRIDGE_DEVELOPMENT',raising=False)
    core=SimpleNamespace(settings=SimpleNamespace(data_dir=tmp_path),secrets=SecretBox.from_file(tmp_path/'key'),
                         get_credentials=lambda _:dict(shop_domain='test.myshopify.com'))
    app=FastAPI(); store=mount_orders(app,core,lambda _:None)
    return app,store

def test_direct_access_and_forged_forwarding_headers_rejected(workspace):
    app,_=workspace
    with TestClient(app) as client:
        assert client.get('/orders',headers={'x-forwarded-for':'172.30.32.2','x-ingress-path':'/api/hassio_ingress/fake'}).status_code==403

def test_ingress_csrf_and_default_off(workspace,monkeypatch):
    monkeypatch.setenv('BRIDGE_DEVELOPMENT','1')
    app,store=workspace
    with TestClient(app) as client:
        page=client.get('/orders')
        assert page.status_code==200
        assert 'reconnect=true&amp;reconnect_delay=3000' in page.text
        status=client.get('/orders/status').json()
        assert status['instance']
        assert status['instance'] in page.text
        assert 's.instance!==cfg.instance' in page.text
        assert 'test.myshopify.com' in page.text
        assert client.post('/orders/scan').status_code==403
        csrf=re.search(r'"csrf": "([^"]+)"',page.text)[1]
        data=dict(shop_id='7496165985360775303',shop_name='Example shop',target_shop='test.myshopify.com',weights={'123456789':200},carriers={},enabled=False)
        assert client.post('/orders/settings',json=data,headers={'x-order-csrf':csrf}).status_code==200
        assert not store.settings()['enabled']
        data['shop_id']='9999999999999999999'
        assert client.post('/orders/settings',json=data,headers={'x-order-csrf':csrf}).status_code==400

def test_browser_socket_rejects_missing_token(workspace,monkeypatch):
    from starlette.websockets import WebSocketDisconnect
    monkeypatch.setenv('BRIDGE_DEVELOPMENT','1')
    app,_=workspace
    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect('/orders/desktop/websockify'): pass

@pytest.mark.parametrize('status,expected',[('Awaiting packing',1),('Awaiting shipment',0),('Awaiting collection',0)])
def test_manual_import_only_packing_with_timer_off_and_does_not_repeat(tmp_path,monkeypatch,status,expected):
    import threading
    import app.order_web as web
    from app.tests.test_orders import sample
    monkeypatch.setenv('BRIDGE_DEVELOPMENT','1')
    finished=threading.Event(); created=[]; inspected=[]
    class Browser:
        def __init__(self,*args,**kwargs): pass
        def start(self): pass
        def close(self): pass
        def scan_cancelled_ids(self):return []
        def scan_ids(self): return [sample().order_id]
        def detail(self,order_id): inspected.append(order_id); return replace(sample(),status=status)
    class Shopify:
        def __init__(self,*args): pass
        async def check_scopes(self,**kwargs): pass
        async def find(self,_): return {'id':'gid://shopify/Order/1'} if created else None
        async def create(self,order): created.append(order);return {'id':'gid://shopify/Order/1'}
        async def tracking(self,_): return {'shipments':[]}
    original=web.OrderStore.configure
    def configure(self,**values):
        original(self,**values)
        if values.get('last_message','').startswith('Scan complete:'): finished.set()
    monkeypatch.setattr(web,'TikTokBrowser',Browser);monkeypatch.setattr(web,'OrderShopify',Shopify)
    monkeypatch.setattr(web.OrderStore,'configure',configure)
    core=SimpleNamespace(settings=SimpleNamespace(data_dir=tmp_path),secrets=SecretBox.from_file(tmp_path/'key'),
                         get_credentials=lambda _:dict(shop_domain='test.myshopify.com'))
    app=FastAPI();store=mount_orders(app,core,lambda _:None)
    store.configure(shop_id=sample().shop_id,shop_name='Test',target_shop='test.myshopify.com',preview_verified=True)
    from dataclasses import replace
    historical=replace(sample(),order_id='999999999999999999',status='Awaiting collection')
    store.record(historical,'linked','Already dispatched','gid://shopify/Order/999')
    with TestClient(app) as client:
        csrf=re.search(r'"csrf": "([^"]+)"',client.get('/orders').text)[1]
        assert client.post('/orders/import',headers={'x-order-csrf':csrf}).status_code==200
        assert finished.wait(3)
        assert len(created)==expected and not store.settings()['enabled']
        finished.clear()
        assert client.post('/orders/import',headers={'x-order-csrf':csrf}).status_code==200
        assert finished.wait(3)
        assert len(created)==expected
        assert inspected==[sample().order_id]*(1 if expected else 2)

def test_packing_result_view_excludes_previous_completed_orders(workspace,monkeypatch):
    from app.tests.test_orders import sample
    monkeypatch.setenv('BRIDGE_DEVELOPMENT','1'); app,store=workspace
    store.record(sample(),'linked','Old completed order','gid://shopify/Order/999')
    store.configure(active_packing_ids=[],shop_id=sample().shop_id)
    with TestClient(app) as client:
        assert sample().order_id not in client.get('/orders').text

def test_import_button_requires_preview(workspace,monkeypatch):
    monkeypatch.setenv('BRIDGE_DEVELOPMENT','1');app,_=workspace
    with TestClient(app) as client:
        csrf=re.search(r'"csrf": "([^"]+)"',client.get('/orders').text)[1]
        assert client.post('/orders/import',headers={'x-order-csrf':csrf}).status_code==400

def test_scan_failure_reports_stage_and_type_without_exception_content(tmp_path,monkeypatch):
    import threading
    import app.order_web as web
    monkeypatch.setenv('BRIDGE_DEVELOPMENT','1')
    finished=threading.Event()
    class Browser:
        def __init__(self,*args,**kwargs): pass
        def start(self): pass
        def close(self): pass
        def scan_cancelled_ids(self):return []
        def scan_ids(self): raise TimeoutError('private customer or session data')
    class Shopify:
        def __init__(self,*args): pass
        async def check_scopes(self,**kwargs): pass
    original=web.OrderStore.configure
    def configure(self,**values):
        original(self,**values)
        if values.get('last_message','').startswith('Scan stopped'): finished.set()
    monkeypatch.setattr(web,'TikTokBrowser',Browser); monkeypatch.setattr(web,'OrderShopify',Shopify)
    monkeypatch.setattr(web.OrderStore,'configure',configure)
    core=SimpleNamespace(settings=SimpleNamespace(data_dir=tmp_path),secrets=SecretBox.from_file(tmp_path/'key'),
                         get_credentials=lambda _:dict(shop_domain='test.myshopify.com'))
    app=FastAPI(); store=mount_orders(app,core,lambda _:None)
    store.configure(target_shop='test.myshopify.com')
    with TestClient(app) as client:
        csrf=re.search(r'"csrf": "([^"]+)"',client.get('/orders').text)[1]
        assert client.post('/orders/scan',headers={'x-order-csrf':csrf}).status_code==200
        assert finished.wait(3)
        message=client.get('/orders/status').json()['message']
        assert 'TikTok shipping queue' in message and 'TimeoutError' in message
        assert 'private' not in message

@pytest.mark.parametrize('valid_order',[True,False])
def test_review_order_does_not_block_verified_orders(tmp_path,monkeypatch,valid_order):
    import threading
    import app.order_web as web
    from app.tests.test_orders import sample
    from app.order_models import OrderProblem
    monkeypatch.setenv('BRIDGE_DEVELOPMENT','1')
    finished=threading.Event(); created=[]
    broken='999999999999999999'
    class Browser:
        def __init__(self,*args,**kwargs): pass
        def start(self): pass
        def close(self): pass
        def scan_cancelled_ids(self):return []
        def scan_ids(self): return [broken,*([sample().order_id] if valid_order else [])]
        def detail(self,order_id):
            if order_id==broken: raise OrderProblem('Source page layout requires review')
            return sample()
    class Shopify:
        def __init__(self,*args): pass
        async def check_scopes(self,**kwargs): pass
        async def find(self,_): return None
        async def create(self,order): created.append(order.order_id); return {'id':'gid://shopify/Order/1'}
        async def tracking(self,_): return {'shipments':[]}
    original=web.OrderStore.configure
    def configure(self,**values):
        original(self,**values)
        if values.get('last_message','').startswith('Scan complete:'): finished.set()
    monkeypatch.setattr(web,'TikTokBrowser',Browser); monkeypatch.setattr(web,'OrderShopify',Shopify)
    monkeypatch.setattr(web.OrderStore,'configure',configure)
    core=SimpleNamespace(settings=SimpleNamespace(data_dir=tmp_path),secrets=SecretBox.from_file(tmp_path/'key'),
                         get_credentials=lambda _:dict(shop_domain='test.myshopify.com'))
    app=FastAPI(); store=mount_orders(app,core,lambda _:None)
    store.configure(shop_id=sample().shop_id,shop_name='Test',target_shop='test.myshopify.com')
    with TestClient(app) as client:
        csrf=re.search(r'"csrf": "([^"]+)"',client.get('/orders').text)[1]
        headers={'x-order-csrf':csrf}
        assert client.post('/orders/scan',headers=headers).status_code==200
        assert finished.wait(3)
        assert store.settings()['preview_verified'] is valid_order
        assert store.get(sample().shop_id,broken)['state']=='review'
        finished.clear()
        result=client.post('/orders/import',headers=headers)
        assert result.status_code==(200 if valid_order else 400)
        if valid_order: assert finished.wait(3)
        assert created==([sample().order_id] if valid_order else [])


def test_clear_display_keeps_order_identity_and_uses_csrf(tmp_path,monkeypatch):
    from app.tests.test_orders import sample
    monkeypatch.setenv('BRIDGE_DEVELOPMENT','1')
    core=SimpleNamespace(settings=SimpleNamespace(data_dir=tmp_path),secrets=SecretBox.from_file(tmp_path/'key'),
                         get_credentials=lambda _:dict(shop_domain='test.myshopify.com'))
    app=FastAPI();store=mount_orders(app,core,lambda _:None)
    order=sample();store.record(order,'linked','Imported into Shopify','gid://shopify/Order/1')
    with TestClient(app) as client:
        page=client.get('/orders').text
        assert '<meta charset="utf-8">' in page
        csrf=re.search(r'"csrf": "([^"]+)"',page)[1]
        assert client.post('/orders/clear-results').status_code==403
        assert client.post('/orders/clear-results',headers={'x-order-csrf':csrf}).status_code==200
        assert store.get(order.shop_id,order.order_id)['shopify_id']=='gid://shopify/Order/1'
        assert order.order_id not in client.get('/orders').text
        assert client.get('/orders/status').json()['results_hidden'] is True


def test_restart_marks_persisted_scan_interrupted(tmp_path,monkeypatch):
    monkeypatch.setenv('BRIDGE_DEVELOPMENT','1')
    core=SimpleNamespace(settings=SimpleNamespace(data_dir=tmp_path),secrets=SecretBox.from_file(tmp_path/'key'),
                         get_credentials=lambda _:dict(shop_domain='test.myshopify.com'))
    store=mount_orders(FastAPI(),core,lambda _:None)
    store.configure(latest_run={'state':'running','mode':'import','started_at':'2026-10-30T12:00:00Z'})
    app=FastAPI();mount_orders(app,core,lambda _:None)
    with TestClient(app) as client:
        run=client.get('/orders/status').json()['latest_run']
        assert run['state']=='failed'
        assert 'interrupted' in run['message']


@pytest.mark.parametrize('state,shopify_id,skip',[
    ('linked','gid://shopify/Order/1',True),
    ('linked',None,False),('preview',None,False),
    ('review','gid://shopify/Order/1',False),
    ('validation_review','gid://shopify/Order/1',False),
    ('uncertain','gid://shopify/Order/1',False),
    ('tracking_uncertain','gid://shopify/Order/1',False),
])
def test_scan_skips_confirmed_imports_before_browser_detail(tmp_path,monkeypatch,state,shopify_id,skip):
    import threading
    import app.order_web as web
    from app.tests.test_orders import sample
    monkeypatch.setenv('BRIDGE_DEVELOPMENT','1')
    finished=threading.Event();inspected=[];lookups=[]
    order=sample()
    class Browser:
        def __init__(self,*args,**kwargs):pass
        def start(self):pass
        def close(self):pass
        def scan_cancelled_ids(self):return []
        def scan_ids(self):return [order.order_id,order.order_id]
        def detail(self,identity):inspected.append(identity);return order
    class Shopify:
        def __init__(self,*args):pass
        async def check_scopes(self,**kwargs):pass
        async def find(self,identity):lookups.append(identity);return None
    original=web.OrderStore.configure
    def configure(self,**values):
        original(self,**values)
        if values.get('latest_run',{}).get('state')=='completed':finished.set()
    monkeypatch.setattr(web,'TikTokBrowser',Browser)
    monkeypatch.setattr(web,'OrderShopify',Shopify)
    monkeypatch.setattr(web.OrderStore,'configure',configure)
    core=SimpleNamespace(settings=SimpleNamespace(data_dir=tmp_path),secrets=SecretBox.from_file(tmp_path/'key'),
        get_credentials=lambda _:dict(shop_domain='test.myshopify.com'))
    app=FastAPI();store=mount_orders(app,core,lambda _:None)
    store.configure(shop_id=order.shop_id,target_shop='test.myshopify.com')
    store.record(order,state,'Keep this record',shopify_id,tracking=[{'carrier':'Royal Mail','number':'ABC'}] if skip else None)
    before=store.get(order.shop_id,order.order_id)
    with TestClient(app) as client:
        csrf=re.search(r'"csrf": "([^"]+)"',client.get('/orders').text)[1]
        assert client.post('/orders/scan',headers={'x-order-csrf':csrf}).status_code==200
        assert finished.wait(3)
        assert inspected==([] if skip else [order.order_id])
        assert lookups==([] if skip else [order.order_id])
        if skip:
            assert store.get(order.shop_id,order.order_id)==before
            assert store.settings()['latest_run']['counts']['existing']==1
            assert store.settings()['preview_verified'] is True

@pytest.mark.parametrize('confirmed,dry,prior',[(False,False,False),(True,True,False),(True,False,False),(False,False,True)])
def test_tiktok_cancellation_detected_outside_packing_queue(tmp_path,monkeypatch,confirmed,dry,prior):
    import threading
    import app.order_web as web
    from app.tests.test_orders import sample
    monkeypatch.setenv('BRIDGE_DEVELOPMENT','1')
    finished=threading.Event();calls=[];order=sample()
    class Browser:
        def __init__(self,*args,**kwargs):pass
        def start(self):pass
        def close(self):pass
        def scan_ids(self):return []
        def scan_cancelled_ids(self):
            if prior:raise TimeoutError('TikTok unavailable')
            return [order.order_id] if confirmed else []
        def detail(self,*args):raise AssertionError('cancelled order must not need full details')
    class Shopify:
        def __init__(self,*args):pass
        async def check_scopes(self,**kwargs):pass
        async def cancel(self,source,id,**kwargs):
            calls.append(id);return {'cancelled':True}
    original=web.OrderStore.configure
    def configure(self,**values):
        original(self,**values)
        if values.get('last_message','').startswith('Scan complete:'):finished.set()
    monkeypatch.setattr(web,'TikTokBrowser',Browser);monkeypatch.setattr(web,'OrderShopify',Shopify)
    monkeypatch.setattr(web.OrderStore,'configure',configure)
    core=SimpleNamespace(settings=SimpleNamespace(data_dir=tmp_path),secrets=SecretBox.from_file(tmp_path/'key'),
        get_credentials=lambda _:dict(shop_domain='test.myshopify.com'))
    app=FastAPI();store=mount_orders(app,core,lambda _:None)
    store.configure(shop_id=order.shop_id,target_shop='test.myshopify.com',preview_verified=True)
    if prior:
        from dataclasses import replace
        order=replace(order,status='Cancelled')
    store.record(order,'cancellation_pending' if prior else 'linked','Imported','gid://shopify/Order/1')
    with TestClient(app) as client:
        csrf=re.search(r'"csrf": "([^"]+)"',client.get('/orders').text)[1]
        assert client.post('/orders/'+('scan' if dry else 'import'),headers={'x-order-csrf':csrf}).status_code==200
        assert finished.wait(3)
        assert calls==(['gid://shopify/Order/1'] if (confirmed or prior) and not dry else [])
        assert store.get(order.shop_id,order.order_id)['state']==('cancelled' if (confirmed or prior) and not dry else 'linked')
        if (confirmed or prior) and not dry:assert 'Cancelled in Shopify after TikTok cancellation' in client.get('/orders').text
