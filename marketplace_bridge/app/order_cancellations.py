"""Cancel only explicitly cancelled marketplace orders with durable Shopify links."""
from dataclasses import replace
from contextlib import asynccontextmanager
from .order_models import SourceOrder, OrderProblem, CancellationManualReview


@asynccontextmanager
async def unlocked():
    yield


async def sync_cancellations(store,shopify,shop_id,cancelled_ids,*,writes,lock_for=None,new_only=False):
    for row in store.cancellation_candidates(shop_id):
        source_id=row['source_id']
        confirmed_before=(row['state'] in {'cancellation_pending','cancellation_review'}
            and row['payload'].get('status')=='Cancelled')
        if new_only and confirmed_before:continue
        if source_id not in cancelled_ids and not confirmed_before:continue
        if not writes:continue
        lock=lock_for(shop_id,source_id) if lock_for else unlocked()
        async with lock:
            row=store.get(shop_id,source_id)
            if not row or row['state']=='cancelled':continue
            source=replace(SourceOrder(**row['payload']),status='Cancelled')
            jobs=store.settings().get('cancellation_jobs',{})
            attempted=store.settings().get('cancellation_attempted',[])
            def before_submit():
                latest=store.settings().get('cancellation_attempted',[])
                if row['shopify_id'] not in latest:latest.append(row['shopify_id'])
                store.configure(cancellation_attempted=latest)
                store.record(source,'cancellation_pending','Submitting Shopify cancellation',row['shopify_id'])
            try:
                result=await shopify.cancel(source,row['shopify_id'],job_id=jobs.get(row['shopify_id']),
                    allow_submit=row['shopify_id'] not in attempted,before_submit=before_submit)
                if result.get('job_id'):
                    jobs=store.settings().get('cancellation_jobs',{})
                    jobs[row['shopify_id']]=result['job_id'];store.configure(cancellation_jobs=jobs)
                store.record(source,'cancelled' if result['cancelled'] else 'cancellation_pending',
                    'Cancelled in Shopify after TikTok cancellation' if result['cancelled'] else 'Shopify cancellation submitted; awaiting confirmation',row['shopify_id'])
            except Exception as exc:
                message=str(exc) if isinstance(exc,OrderProblem) else 'Cancellation could not be confirmed; next scan will retry'
                manual=isinstance(exc,CancellationManualReview)
                if manual:
                    settled=store.settings().get('cancellation_settled',[])
                    if row['shopify_id'] not in settled:settled.append(row['shopify_id'])
                    store.configure(cancellation_settled=settled)
                store.record(source,'cancellation_review' if manual else 'cancellation_pending',message,row['shopify_id'])
