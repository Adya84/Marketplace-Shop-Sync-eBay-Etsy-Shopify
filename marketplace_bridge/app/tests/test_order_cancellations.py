import pytest
from app.order_cancellations import sync_cancellations
from app.order_store import OrderStore
from app.order_models import OrderProblem, CancellationManualReview
from app.security import SecretBox
from app.tests.test_orders import sample

@pytest.mark.asyncio
@pytest.mark.parametrize('initial_state',['linked','validation_review','tracking_uncertain'])
async def test_cancellations_only_affect_confirmed_linked_source_ids_and_persist_jobs(tmp_path,initial_state):
    store=OrderStore(tmp_path/'orders.db',SecretBox.from_file(tmp_path/'key'))
    order=sample();store.record(order,initial_state,'Imported','gid://shopify/Order/1')
    calls=[]
    class Shopify:
        async def cancel(self,source,id,job_id=None,**kwargs):
            calls.append((source.order_id,id,job_id))
            return {'cancelled':bool(job_id),'job_id':'gid://shopify/Job/2'}
    await sync_cancellations(store,Shopify(),order.shop_id,set(),writes=True)
    await sync_cancellations(store,Shopify(),order.shop_id,{order.order_id},writes=False)
    assert calls==[] and store.get(order.shop_id,order.order_id)['state']==initial_state
    await sync_cancellations(store,Shopify(),order.shop_id,{order.order_id},writes=True)
    assert store.get(order.shop_id,order.order_id)['state']=='cancellation_pending'
    reopened=OrderStore(store.path,store.box)
    await sync_cancellations(reopened,Shopify(),order.shop_id,{order.order_id},writes=True)
    assert calls[-1][2]=='gid://shopify/Job/2'
    assert reopened.get(order.shop_id,order.order_id)['state']=='cancelled'
    await sync_cancellations(reopened,Shopify(),order.shop_id,{order.order_id},writes=True)
    assert len(calls)==2

@pytest.mark.asyncio
async def test_cancellation_failures_remain_reviewable(tmp_path):
    store=OrderStore(tmp_path/'orders.db',SecretBox.from_file(tmp_path/'key'))
    order=sample();store.record(order,'linked','Imported','gid://shopify/Order/1')
    class Shopify:
        async def cancel(self,*args,**kwargs):raise CancellationManualReview('Shopify order has already shipped')
    await sync_cancellations(store,Shopify(),order.shop_id,{order.order_id},writes=True)
    row=store.get(order.shop_id,order.order_id)
    assert row['state']=='cancellation_review' and 'already shipped' in row['message']
    assert row['shopify_id']=='gid://shopify/Order/1'

@pytest.mark.asyncio
async def test_lost_cancel_response_is_reconciled_without_resubmitting(tmp_path):
    from app.order_shopify import OrderShopify,CANCEL_STATUS,CANCEL_ORDER
    store=OrderStore(tmp_path/'orders.db',SecretBox.from_file(tmp_path/'key'))
    order=sample();store.record(order,'linked','Imported','gid://shopify/Order/1')
    calls=[];cancelled=False
    class API:
        async def graphql(self,query,variables=None):
            calls.append(query)
            if query==CANCEL_STATUS:
                return {'order':{'id':'gid://shopify/Order/1','tags':[
                    'Shop Sync order import',f'TikTokOrderID:{order.order_id}',f'TikTokShopID:{order.shop_id}'],
                    'cancelledAt':'2026-12-11T12:00:00Z' if cancelled else None,
                    'displayFulfillmentStatus':'UNFULFILLED','fulfillments':[]}}
            if query==CANCEL_ORDER:raise TimeoutError('response lost')
    await sync_cancellations(store,OrderShopify(API()),order.shop_id,{order.order_id},writes=True)
    assert store.get(order.shop_id,order.order_id)['state']=='cancellation_pending'
    reopened=OrderStore(store.path,store.box)
    await sync_cancellations(reopened,OrderShopify(API()),order.shop_id,set(),writes=True)
    assert calls.count(CANCEL_ORDER)==1
    cancelled=True
    await sync_cancellations(reopened,OrderShopify(API()),order.shop_id,set(),writes=True)
    assert reopened.get(order.shop_id,order.order_id)['state']=='cancelled'
    assert calls.count(CANCEL_ORDER)==1

@pytest.mark.asyncio
async def test_manual_cancellation_review_is_not_repeated(tmp_path):
    from app.order_models import CancellationManualReview
    store=OrderStore(tmp_path/'orders.db',SecretBox.from_file(tmp_path/'key'))
    order=sample();store.record(order,'linked','Imported','gid://shopify/Order/1')
    calls=[]
    class Shopify:
        async def cancel(self,*args,**kwargs):
            calls.append(True);kwargs['before_submit']();raise CancellationManualReview('Already shipped')
    await sync_cancellations(store,Shopify(),order.shop_id,{order.order_id},writes=True)
    reopened=OrderStore(store.path,store.box)
    await sync_cancellations(reopened,Shopify(),order.shop_id,{order.order_id},writes=True)
    assert calls==[True]
    assert reopened.get(order.shop_id,order.order_id)['state']=='cancellation_review'


@pytest.mark.asyncio
async def test_pending_cancellation_is_not_polled_again_during_discovery(tmp_path):
    from dataclasses import replace
    store=OrderStore(tmp_path/'orders.db',SecretBox.from_file(tmp_path/'key'))
    order=replace(sample(),status='Cancelled')
    store.record(order,'cancellation_pending','Submitted','gid://shopify/Order/1')
    store.configure(cancellation_jobs={'gid://shopify/Order/1':'gid://shopify/Job/1'})
    calls=[]
    class Shopify:
        async def cancel(self,*args,**kwargs):
            calls.append(True);return {'cancelled':False,'job_id':'gid://shopify/Job/1'}
    await sync_cancellations(store,Shopify(),order.shop_id,set(),writes=True)
    await sync_cancellations(store,Shopify(),order.shop_id,{order.order_id},writes=True,new_only=True)
    assert calls==[True]
