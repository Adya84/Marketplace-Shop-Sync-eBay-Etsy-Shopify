"""Order-only Shopify operations. Never create products or charge a buyer."""
from .order_models import OrderProblem, CancellationManualReview, money


FIND_ORDER = '''query BridgeFindOrder($query: String!) {
  orders(first: 10, query: $query) {
    nodes { id tags cancelledAt displayFinancialStatus displayFulfillmentStatus totalPriceSet{shopMoney{amount currencyCode}}
      shippingAddress{firstName lastName address1 address2 city zip countryCodeV2} }
    pageInfo { hasNextPage }
  }
}'''
CREATE_ORDER = '''mutation BridgeCreateOrder($order: OrderCreateOrderInput!, $options: OrderCreateOptionsInput) {
  orderCreate(order: $order, options: $options) {
    order { id name displayFinancialStatus displayFulfillmentStatus totalPriceSet{shopMoney{amount currencyCode}}
      shippingAddress{firstName lastName address1 address2 city zip countryCodeV2} }
    userErrors { field message }
  }
}'''
ORDER_TRACKING = '''query BridgeOrderTracking($id: ID!) {
  order(id: $id) {
    cancelledAt displayFulfillmentStatus
    fulfillments(first: 50) { status trackingInfo { number company } }
  }
}'''
CANCEL_STATUS = """query BridgeCancellationStatus($id: ID!) {
  order(id: $id) { id tags cancelledAt displayFulfillmentStatus fulfillments(first: 50) { status } }
}"""
CANCEL_ORDER = """mutation BridgeCancelOrder($id: ID!, $note: String!) {
  orderCancel(orderId: $id, reason: OTHER, refund: false, restock: false,
    notifyCustomer: false, staffNote: $note) {
    job { id done } orderCancelUserErrors { field message }
  }
}"""
CANCEL_JOB = """query BridgeCancellationJob($id: ID!) { job(id: $id) { done } }"""
SCOPES = '{ currentAppInstallation { accessScopes { handle } } }'
CUSTOMER_FIND='''query BridgeCustomer($query:String!){customers(first:10,query:$query){
 nodes{id defaultEmailAddress{emailAddress}} pageInfo{hasNextPage}}}'''
CUSTOMER_CREATE='''mutation BridgeCustomerCreate($input:CustomerInput!){customerCreate(input:$input){
 customer{id} userErrors{field message}}}'''


def shipping_address(source):
    address=dict(source.address)
    # Shopify requires a surname even when TikTok supplies only one name.
    # Move that exact name, rather than inventing or duplicating one.
    if not str(address.get('lastName') or '').strip():
        address['lastName']=str(address.get('firstName') or '').strip()
        address['firstName']=''
    return address


def verify_shipping_address(address,expected=None):
    if not address or any(not str(address.get(key) or '').strip()
                          for key in ('address1','city','zip','countryCodeV2')) or not str(address.get('lastName') or '').strip():
        raise OrderProblem('Shopify shipping address is missing or incomplete; review before shipping')
    if expected:
        def normal(value): return ' '.join(str(value or '').split()).casefold()
        pairs=[(key,key) for key in ('address1','address2','city')]+[('countryCodeV2','countryCode')]
        if (any(normal(address.get(left))!=normal(expected.get(right)) for left,right in pairs) or
                normal(address.get('zip')).replace(' ','')!=normal(expected.get('zip')).replace(' ','') or
                normal(' '.join(str(address.get(k) or '') for k in ('firstName','lastName')))!=
                normal(' '.join(str(expected.get(k) or '') for k in ('firstName','lastName')))):
            raise OrderProblem('Shopify shipping address differs from TikTok; review before shipping')


def build_order(source):
    source.validate()
    if money(source.tax) != 0 and source.marketplace!='Etsy':
        raise OrderProblem('Non-zero marketplace tax requires review before import')
    def price(value): return {'shopMoney':{'amount':str(value),'currencyCode':source.currency}}
    result={'order':{
        'currency':source.currency,'financialStatus':'PAID',
        'sourceName':'Shop Sync '+source.marketplace,'sourceIdentifier':source.order_id,
        'sourceUrl':(f'https://www.etsy.com/your/orders/sold?order_id={source.order_id}' if source.marketplace=='Etsy' else f'https://seller-uk.tiktok.com/order/detail?order_no={source.order_id}&shop_region=GB'),
        'tags':[f'{source.marketplace}OrderID:{source.order_id}',f'{source.marketplace}ShopID:{source.shop_id}','Shop Sync order import'],
        'note':f'Paid on {"TikTok Shop" if source.marketplace=="TikTok" else source.marketplace}. Source order {source.order_id}. Do not collect payment again.'+
               ('\nDelivery instructions: '+source.delivery_instructions if source.delivery_instructions else ''),
        'shippingAddress':shipping_address(source),'taxesIncluded':False,
        'lineItems':[{'title':item['title'],'variantTitle':item.get('variant',''),
                      'sku':item.get('sku',''),'quantity':item['quantity'],
                      'priceSet':price(item['unit_price']),'taxable':False,'requiresShipping':True,
                      'weight':{'value':item['weight_grams'],'unit':'GRAMS'}} for item in source.items],
        'shippingLines':[{'title':source.marketplace+' seller shipping','priceSet':price(source.shipping)}],
    },'options':{'sendReceipt':False,'sendFulfillmentReceipt':False,'inventoryBehaviour':'BYPASS'}}
    if source.import_discount:
        result['order']['discountCode']={'itemFixedDiscountCode':{
            'code':source.marketplace.upper()+'-BUYER-ADJUSTMENT','amountSet':price(source.import_discount)}}
        result['order']['note']+=('\nPostage import: customer-paid total GBP '+str(source.amount)+
            '; buyer-side adjustment GBP '+str(source.import_discount)+
            '. This is not a seller settlement; marketplace fees and funded promotions are settled separately.')
    if money(source.tax):
        base=sum((money(item['unit_price'])*item['quantity'] for item in source.items),money('0.00'))-source.import_discount
        if base<=0: raise OrderProblem('Etsy tax has no merchandise base; review before import')
        result['order']['taxLines']=[{'title':'Etsy reported tax/VAT',
            'priceSet':price(source.tax),'rate':str(money(source.tax)/base),'channelLiable':None}]
        for item in result['order']['lineItems']: item['taxable']=True
        result['order']['note']+='\nEtsy reported tax/VAT GBP '+source.tax+'. Imported aggregate amount; remittance liability is not inferred.'
    return result


class OrderShopify:
    def __init__(self,client,marketplace='TikTok'):
        if marketplace not in {'TikTok','Etsy'}: raise OrderProblem('Unsupported source marketplace')
        self.client=client; self.marketplace=marketplace

    async def check_scopes(self,*,writes=True):
        data=await self.client.graphql(SCOPES)
        scopes={x['handle'] for x in data['currentAppInstallation']['accessScopes']}
        required={'read_orders'}
        if writes:
            required|={'write_customers','write_orders'}
        available=scopes|({'read_orders'} if 'write_orders' in scopes else set())|(
            {'read_customers'} if 'write_customers' in scopes else set())
        if not required<=available:
            raise OrderProblem('Shopify app permissions are incomplete. The publisher must add order and customer permissions before reconnecting')
        return scopes

    async def find(self,order_id):
        if not str(order_id).isdigit(): raise OrderProblem('Invalid TikTok order ID')
        tag=f'{self.marketplace}OrderID:{order_id}'
        data=await self.client.graphql(FIND_ORDER,{'query':f'tag:"{tag}"'})
        connection=data['orders']
        matches=[x for x in connection['nodes'] if tag in x.get('tags',[])]
        if len(matches)>1 or connection['pageInfo']['hasNextPage']:
            raise OrderProblem('Multiple Shopify matches require review')
        if matches:
            verify_shipping_address(matches[0].get('shippingAddress'))
        return matches[0] if matches else None

    async def create(self,source):
        if source.marketplace!=self.marketplace: raise OrderProblem('Source marketplace does not match importer')
        variables=build_order(source)
        payload=variables['order']
        customer=None
        if source.email:
            # Validation above excludes quotes/whitespace; escape Shopify search syntax too.
            email=source.email.replace('\\','\\\\').replace('"','\\"')
            data=await self.client.graphql(CUSTOMER_FIND,{'query':f'email:"{email}"'})
            connection=data['customers']
            matches=[c for c in connection['nodes'] if
                     (c.get('defaultEmailAddress') or {}).get('emailAddress','').casefold()==source.email.casefold()]
            if len(matches)>1 or connection['pageInfo']['hasNextPage']:
                raise OrderProblem('Customer identity is ambiguous; review before import')
            if matches: customer=matches[0]
        if not customer:
            details={k:source.address.get(k,'') for k in ('firstName','lastName')}
            if source.email: details['email']=source.email
            details['tags']=[f'{source.marketplace}ShopID:{source.shop_id}']
            result=(await self.client.graphql(CUSTOMER_CREATE,{'input':details}))['customerCreate']
            if result['userErrors'] or not result.get('customer'):
                raise OrderProblem('Shopify customer creation needs review')
            customer=result['customer']
        payload['customer']={'toAssociate':{'id':customer['id']}}
        result=(await self.client.graphql(CREATE_ORDER,variables))['orderCreate']
        order=result.get('order')
        if result['userErrors'] or not order or order['displayFinancialStatus']!='PAID' or order['displayFulfillmentStatus']!='UNFULFILLED':
            raise OrderProblem('Shopify order creation needs review')
        total=order['totalPriceSet']['shopMoney']
        if total['currencyCode']!=source.currency or money(total['amount'])!=source.amount:
            raise OrderProblem('Shopify order total differs from TikTok; review order before shipping')
        verify_shipping_address(order.get('shippingAddress'),payload['shippingAddress'])
        return order

    async def cancel(self,source,shopify_id,job_id=None,*,allow_submit=True,before_submit=lambda:None):
        source.validate_identity()
        if source.marketplace!=self.marketplace:raise CancellationManualReview('Cancellation marketplace does not match')
        order=(await self.client.graphql(CANCEL_STATUS,{'id':shopify_id})).get('order')
        expected={'Shop Sync order import',f'{self.marketplace}OrderID:{source.order_id}',f'{self.marketplace}ShopID:{source.shop_id}'}
        if not order or order['id']!=shopify_id or not expected<=set(order.get('tags',[])):
            raise CancellationManualReview('Shopify cancellation identity could not be verified')
        if order.get('cancelledAt'):return {'cancelled':True,'job_id':job_id}
        if order.get('displayFulfillmentStatus')!='UNFULFILLED' or any(f.get('status')=='SUCCESS' for f in order.get('fulfillments',[])):
            raise CancellationManualReview('Shopify order has already shipped or has active fulfillment; review cancellation manually')
        if job_id:
            job=(await self.client.graphql(CANCEL_JOB,{'id':job_id})).get('job')
            if not job:raise CancellationManualReview('Shopify cancellation job is unavailable; review before retrying')
            if job['done']:raise CancellationManualReview('Shopify cancellation finished without confirmed cancellation; review manually')
            return {'cancelled':False,'job_id':job_id}
        if not allow_submit:raise OrderProblem('Previous Shopify cancellation response was lost; verify the linked order before retrying')
        before_submit()
        result=(await self.client.graphql(CANCEL_ORDER,{'id':shopify_id,
            'note':f'Cancelled on {self.marketplace}. Source order {source.order_id}. Refund handled on marketplace.'}))['orderCancel']
        if result['orderCancelUserErrors'] or not result.get('job'):
            raise CancellationManualReview('Shopify refused cancellation; review the linked order')
        return {'cancelled':False,'job_id':result['job']['id']}

    async def unfulfilled_order_ids(self,order_ids):
        query="""query BridgeCancellationCandidates($ids: [ID!]!) {
          nodes(ids: $ids) { ... on Order { id cancelledAt displayFulfillmentStatus } }
        }"""
        eligible=set()
        for offset in range(0,len(order_ids),50):
            data=await self.client.graphql(query,{'ids':order_ids[offset:offset+50]})
            eligible.update(node['id'] for node in data['nodes'] if node and not node['cancelledAt']
                and node['displayFulfillmentStatus']=='UNFULFILLED')
        return eligible

    async def fulfilled_order_ids(self,order_ids):
        query='''query BridgeTrackingCandidates($ids: [ID!]!) {
          nodes(ids: $ids) { ... on Order { id cancelledAt displayFulfillmentStatus } }
        }'''
        fulfilled=set()
        for offset in range(0,len(order_ids),50):
            data=await self.client.graphql(query,{'ids':order_ids[offset:offset+50]})
            fulfilled.update(node['id'] for node in data['nodes'] if node and
                             not node['cancelledAt'] and node['displayFulfillmentStatus']=='FULFILLED')
        return fulfilled

    async def tracking(self,shopify_id):
        data=await self.client.graphql(ORDER_TRACKING,{'id':shopify_id})
        order=data['order']
        if not order: raise OrderProblem('Linked Shopify order is unavailable')
        shipments=[]
        for fulfillment in order['fulfillments']:
            if fulfillment['status']!='SUCCESS': continue
            # A successful fulfillment without tracking still counts as a
            # shipment when deciding whether the order is a single parcel.
            for info in fulfillment['trackingInfo'] or [{}]:
                shipments.append({'company':info.get('company') or '', 'number':info.get('number') or '',
                                  'complete':order['displayFulfillmentStatus']=='FULFILLED'})
        return {'cancelledAt':order['cancelledAt'],'shipments':shipments}
