import pytest
from app.order_browser import parse_detail, parse_tracking
from app.order_models import OrderProblem

@pytest.mark.parametrize('label,accepted',[
    ('United Kingdom (Graffidoodle)',True),
    ('GB\nUnited Kingdom (Graffidoodle)',True),
    ('United Kingdom (Other shop)',False),
    ('Graffidoodle customer message',False),
    ('United Kingdom (Graffidoodle extra)',False),
])
def test_current_shop_switcher_requires_exact_shop_identity(label,accepted):
    from app.order_browser import TikTokBrowser
    class Button:
        text=label
        def find_elements(self,*_): return []
        def is_displayed(self): return True
    class Header:
        def find_elements(self,*_): return [Button()]
    class Driver:
        current_url='https://seller-uk.tiktok.com/order'
        def find_elements(self,*_): return [Header()]
    browser=TikTokBrowser('unused',lambda:dict(shop_name='Graffidoodle',shop_id='7496165985360775303'))
    browser.driver=Driver()
    if accepted: browser.guard()
    else:
        with pytest.raises(OrderProblem,match='identity requires review'): browser.guard()

def test_queue_login_redirect_is_detected_before_waiting_for_order_tabs():
    from app.order_browser import TikTokBrowser
    class Driver:
        current_url='https://seller-uk-accounts.tiktok.com/account/login?private=value'
        def get(self,_): pass
        def find_elements(self,*_): raise AssertionError('must not inspect queue while signed out')
    browser=TikTokBrowser('unused',lambda:{})
    browser.driver=Driver()
    with pytest.raises(OrderProblem,match='sign-in expired'):
        browser.scan_ids()

def test_wait_detects_login_redirect_without_waiting_for_timeout():
    from app.order_browser import TikTokBrowser
    class Driver:
        current_url='https://seller-uk-accounts.tiktok.com/account/login'
    browser=TikTokBrowser('unused',lambda:{})
    browser.driver=Driver()
    with pytest.raises(OrderProblem,match='sign-in expired'):
        browser.wait(lambda:False)


def test_wait_allows_shop_header_to_finish_rendering_but_rejects_wrong_shop():
    from app.order_browser import TikTokBrowser
    class Button:
        text='United Kingdom (Graffidoodle)'
        def is_displayed(self): return True
        def find_elements(self,*_): return []
    button=Button()
    class Header:
        def find_elements(self,*_):return [button]
    class Driver:
        current_url='https://seller-uk.tiktok.com/order'
        reads=0
        def find_elements(self,*_):
            self.reads+=1
            return [] if self.reads==1 else [Header()]
    browser=TikTokBrowser('saved-profile',lambda:dict(shop_name='Graffidoodle',shop_id='7496165985360775303'))
    browser.driver=Driver()
    assert browser.wait(lambda:browser.guard() is None)
    button.text='United Kingdom (Other shop)'
    with pytest.raises(OrderProblem,match='identity requires review'):
        browser.wait(lambda:browser.guard() is None)

@pytest.mark.parametrize('message,expected',[
    ('unknown error: net::ERR_CONNECTION_RESET private-token','ERR_CONNECTION_RESET'),
    ('invalid session id private-token','session disconnected'),
    ('tab crashed private-token','tab crashed'),
    ('unexpected private-token','WebDriverException'),
])
def test_driver_diagnostic_never_exposes_raw_errors(message,expected):
    from selenium.common.exceptions import WebDriverException
    from app.order_browser import browser_failure
    assert browser_failure(WebDriverException(message)) == expected

def test_start_reuses_healthy_session_without_navigation():
    from app.order_browser import TikTokBrowser
    class Driver:
        def execute_script(self,script):
            assert script == 'return 1'
            return 1
    browser=TikTokBrowser('saved-profile',lambda:{})
    browser.driver=Driver(); original=browser.driver
    browser.start()
    assert browser.driver is original

@pytest.mark.parametrize('transport',[False,True])
def test_start_reopens_dead_session_with_same_profile(monkeypatch,transport):
    from selenium.common.exceptions import InvalidSessionIdException
    from selenium import webdriver
    from app.order_browser import TikTokBrowser
    calls=[]
    class Dead:
        def execute_script(self,_):
            if transport:
                from urllib3.exceptions import MaxRetryError
                raise MaxRetryError(None,'local-driver')
            raise InvalidSessionIdException('session gone')
        def quit(self):
            calls.append('quit')
            if transport:
                from urllib3.exceptions import MaxRetryError
                raise MaxRetryError(None,'local-driver')
    class Fresh:
        def set_page_load_timeout(self,value): pass
        def get(self,url): calls.append('loaded')
    fresh=Fresh()
    def create(**kwargs):
        assert kwargs['options'].page_load_strategy=='eager'
        assert '--user-data-dir=saved-profile' in kwargs['options'].arguments
        assert kwargs['service'].path=='/usr/local/bin/shop-sync-chromedriver'
        assert kwargs['options'].binary_location=='/usr/bin/chromium-browser'
        calls.append('created')
        return fresh
    monkeypatch.setattr(webdriver,'Chrome',create)
    browser=TikTokBrowser('saved-profile',lambda:{})
    browser.driver=Dead()
    browser.start()
    assert calls == ['quit','created','loaded']
    assert browser.driver is fresh


@pytest.mark.parametrize('permanent',[False,True])
def test_timeout_stops_stalled_load_before_retry_without_losing_profile(monkeypatch,permanent):
    from selenium.common.exceptions import TimeoutException
    from app.order_browser import TikTokBrowser, ORIGIN
    import app.order_browser as module
    calls=[]
    class Driver:
        def get(self,url):
            calls.append('get')
            if permanent or calls.count('get')==1: raise TimeoutException('private page info')
        def execute_script(self,script):
            assert script=='window.stop();'
            calls.append('stop')
    browser=TikTokBrowser('saved-profile',lambda:{});driver=Driver();browser.driver=driver
    monkeypatch.setattr(module.time,'sleep',lambda _:None)
    if permanent:
        with pytest.raises(OrderProblem,match='after 3 attempts'):
            browser.navigate(ORIGIN+'/homepage')
        assert calls==['get','stop']*3
    else:
        browser.navigate(ORIGIN+'/homepage')
        assert calls==['get','stop','get']
    assert browser.driver is driver

@pytest.mark.parametrize('count',[0,1])
@pytest.mark.parametrize('redraw',[False,True])
@pytest.mark.parametrize('cancelled',[False,True])
def test_queue_selects_packing_only_and_uses_filtered_count(count,redraw,cancelled):
    from app.order_browser import TikTokBrowser, ORIGIN
    selected=[False]; reads=[]
    class Element:
        def __init__(self,text='',action=None): self.text=text; self.action=action
        def is_displayed(self): return True
        def click(self):
            if self.action: self.action()
        def get_attribute(self,key): return 'true' if key=='aria-disabled' else ''
    class Input(Element):
        def is_selected(self): return selected[0]
    class Label(Element):
        stale=False
        def click(self):
            super().click(); self.stale=True
        def find_elements(self,*_):
            from selenium.common.exceptions import StaleElementReferenceException
            if self.stale: raise StaleElementReferenceException('React replaced this label')
            return [Input()]
    class Link(Element):
        def __init__(self,i): self.i=i
        def get_attribute(self,_): return ORIGIN+'/order/detail?order_no='+self.i
        def find_element(self,*_): return Element('Cancelled' if cancelled else 'Awaiting packing' if selected[0] else 'Awaiting collection')
    class Driver:
        current_url=ORIGIN+'/order'
        def get(self,_): pass
        def find_elements(self,by,selector):
            if selector=='[role=tab]': return [Element('Cancelled' if cancelled else 'To ship 24')]
            if selector=='button': return [Element('Filter')]
            if selector=='label':
                return [Label(f'Awaiting packing\n({count})',lambda:selected.__setitem__(0,True)),Label('Awaiting collection (23)')]
            if selector.startswith('a[href'):
                reads.append(1)
                if redraw and len(reads)>1:
                    selected[0]=False
                return [Link('11111111111')]*count if selected[0] or cancelled else [Link(str(11111111111+i)) for i in range(24)]
            if selector=='[aria-label="Next"]': return [Element()]
            if selector.startswith('//button'):
                return [Element('Clear all',lambda:selected.__setitem__(0,False))] if 'Clear all' in selector else [Element('Apply')]
            return []
    browser=TikTokBrowser('unused',lambda:{}); browser.driver=Driver()
    browser.guard=lambda:None; browser.main_text=lambda:'Awaiting packing' if count else 'No orders'
    browser.wait=lambda fn:fn()
    assert (browser.scan_cancelled_ids() if cancelled else browser.scan_ids())==['11111111111']*count

@pytest.mark.parametrize('permanent',[False,True])
def test_queue_retries_stale_dom_read_without_replacing_browser(monkeypatch,permanent):
    from selenium.common.exceptions import StaleElementReferenceException
    from app.order_browser import TikTokBrowser
    import app.order_browser as module
    browser=TikTokBrowser('unused',lambda:{})
    browser.driver=object(); original=browser.driver; calls=[]
    def read():
        calls.append(1)
        if permanent or len(calls)==1: raise StaleElementReferenceException('old queue DOM')
        return ['11111111111']
    monkeypatch.setattr(browser,'_scan_ids',read,raising=False)
    monkeypatch.setattr(module.time,'sleep',lambda _:None)
    if permanent:
        with pytest.raises(OrderProblem,match='kept changing'): browser.scan_ids()
    else: assert browser.scan_ids()==['11111111111']
    assert len(calls)==(3 if permanent else 2) and browser.driver is original

@pytest.mark.parametrize('code',['ERR_CONNECTION_RESET','ERR_HTTP2_PROTOCOL_ERROR'])
def test_transient_navigation_retries_without_replacing_signed_in_driver(monkeypatch,code):
    from selenium.common.exceptions import WebDriverException
    from app.order_browser import TikTokBrowser, ORIGIN
    import app.order_browser as module
    calls=[]; reports=[]
    class Driver:
        def get(self,url):
            calls.append(url)
            if len(calls)==1: raise WebDriverException('unknown error: net::'+code+' private-data')
    browser=TikTokBrowser('unused',lambda:{},reports.append); browser.driver=Driver()
    original=browser.driver
    monkeypatch.setattr(module.time,'sleep',lambda _:None)
    browser.navigate(ORIGIN+'/homepage')
    assert calls==[ORIGIN+'/homepage']*2 and browser.driver is original
    assert reports and 'private-data' not in reports[0]

def test_navigation_retry_is_bounded_and_redacts_error(monkeypatch):
    from selenium.common.exceptions import WebDriverException
    from app.order_browser import TikTokBrowser, ORIGIN
    import app.order_browser as module
    calls=[]
    class Driver:
        def get(self,url):
            calls.append(url); raise WebDriverException('net::ERR_NAME_NOT_RESOLVED secret-session')
    browser=TikTokBrowser('unused',lambda:{}); browser.driver=Driver()
    monkeypatch.setattr(module.time,'sleep',lambda _:None)
    with pytest.raises(OrderProblem) as exc: browser.navigate(ORIGIN+'/homepage')
    assert len(calls)==3 and 'ERR_NAME_NOT_RESOLVED' in str(exc.value)
    assert 'secret-session' not in str(exc.value)

def test_non_network_driver_failure_is_not_blindly_retried():
    from selenium.common.exceptions import WebDriverException
    from app.order_browser import TikTokBrowser, ORIGIN
    calls=[]
    class Driver:
        def get(self,url): calls.append(url); raise WebDriverException('invalid session id')
    browser=TikTokBrowser('unused',lambda:{}); browser.driver=Driver()
    with pytest.raises(WebDriverException): browser.navigate(ORIGIN+'/homepage')
    assert len(calls)==1

def test_idle_refresh_uses_existing_browser_and_does_not_start_signed_out_browser():
    from app.order_browser import TikTokBrowser, ORIGIN
    browser=TikTokBrowser('unused',lambda:{})
    assert browser.refresh_idle() is False
    calls=[]
    class Driver:
        current_url=ORIGIN+'/order/detail?order_no=12345678901'
        def refresh(self): calls.append('refresh')
    browser.driver=Driver()
    assert browser.refresh_idle() is True and calls==['refresh']
    browser.driver.current_url='https://seller-uk-accounts.tiktok.com/account/login'
    with pytest.raises(OrderProblem): browser.refresh_idle()
    assert calls==['refresh']

DETAIL = '''Back
576970938340776741
Cancel
Print receipt
More actions
Awaiting packing
Location
GB
Fulfilment Type
Fulfilled by seller
1 parcel
,
1 item included
Parcel 1:
Awaiting packing
Current order
SKU ID: 1729826906594384007
Photo slate
Square 100mm
£6.99 x 1
Order history
Order paid
What your customer paid
Item(s) subtotal after discounts
£6.99
Shipping fee after discounts
£0.00
Total
£6.99
What you earned
£6.35
Customer details
Shipping address
Test Buyer
(+44)7000000000
test@example.invalid
1 Example Road, Glasgow
Glasgow,Scotland,United Kingdom
G52 3RZ'''

def test_parse_visible_detail_preserves_address_and_items():
    order=parse_detail(DETAIL,'7496165985360775303','576970938340776741',{'1729826906594384007':200})
    order.validate()
    assert order.address['address1']=='1 Example Road, Glasgow'
    assert order.address['city']=='Glasgow'
    assert order.address['lastName']=='Buyer'
    assert order.items[0]['quantity']==1
    assert order.total=='6.99'


def test_tiktok_discounted_paid_total_can_import_for_labels():
    from app.order_shopify import build_order
    detail=DETAIL.replace('£6.99 x 1','£11.53 x 2').replace('£6.99','£23.06')
    detail=detail.replace('Total\n£23.06','Total\n£21.52')
    order=parse_detail(detail,'7496165985360775303','576970938340776741',{'1729826906594384007':200})
    payload=build_order(order)['order']
    assert order.total=='21.52'
    assert payload['lineItems'][0]['quantity']==2
    assert payload['lineItems'][0]['priceSet']['shopMoney']['amount']=='11.53'
    assert payload['discountCode']['itemFixedDiscountCode']['amountSet']['shopMoney']['amount']=='1.54'
    assert 'not a seller settlement' in payload['note']


@pytest.mark.parametrize('quantity,unit,subtotal,adjusted',[
    (3,'12.32','36.97','12.33'),
    (2,'12.00','24.01','12.01'),
])
def test_tiktok_rounded_unit_price_preserves_paid_total(quantity,unit,subtotal,adjusted):
    from app.order_shopify import build_order
    detail=DETAIL.replace('1 item included',f'{quantity} items included')
    detail=detail.replace('£6.99 x 1',f'£{unit} x {quantity}').replace('£6.99',f'£{subtotal}')
    source=parse_detail(detail,'7496165985360775303','576970938340776741',{'1729826906594384007':200})
    items=build_order(source)['order']['lineItems']
    assert [(item['quantity'],item['priceSet']['shopMoney']['amount']) for item in items]==[(quantity-1,unit),(1,adjusted)]
    assert all(item['weight']['value']==200 for item in items)
    assert source.total==subtotal


def test_multi_sku_order_with_one_penny_rounding():
    detail=DETAIL.replace('1 item included','3 items included').replace('£6.99','£27.73')
    detail=detail.replace('£27.73 x 1','£8.24 x 1\nSKU ID: 1729753399731329159\nHandled board\nSmall handle\n£9.74 x 2')
    order=parse_detail(detail,'7496165985360775303','576970938340776741',
                       {'1729826906594384007':250,'1729753399731329159':700})
    order.validate()
    assert [(item['quantity'],item['unit_price']) for item in order.items]==[(1,'8.24'),(1,'9.74'),(1,'9.75')]
    assert sum(item['quantity'] for item in order.items)==3


def test_tiktok_incomplete_item_subtotal_is_still_rejected():
    with pytest.raises(OrderProblem,match='subtotal'):
        parse_detail(DETAIL.replace('Item(s) subtotal after discounts\n£6.99',
            'Item(s) subtotal after discounts\n£12.99'),
            '7496165985360775303','576970938340776741',{'1729826906594384007':200})

def test_optional_seller_sku_preserves_title_variant_price_and_source_sku():
    detail=DETAIL.replace('Square 100mm\n£6.99','Square 100mm\nSeller SKU: slate-square\n£6.99')
    order=parse_detail(detail,'7496165985360775303','576970938340776741',{'1729826906594384007':200})
    order.validate()
    assert order.items==[dict(sku='1729826906594384007',title='Photo slate',variant='Square 100mm',
                             unit_price='6.99',quantity=1,weight_grams=200)]

def test_unknown_extra_item_metadata_still_requires_review():
    detail=DETAIL.replace('Square 100mm\n£6.99','Square 100mm\nUnexpected option\n£6.99')
    with pytest.raises(OrderProblem):
        parse_detail(detail,'7496165985360775303','576970938340776741',{})

def test_wrong_order_and_ambiguous_address_fail_closed():
    with pytest.raises(OrderProblem): parse_detail(DETAIL,'7496165985360775303','576970938340776742',{})
    order=parse_detail(DETAIL.replace('1 Example Road, Glasgow','1 Example Road'),'7496165985360775303','576970938340776741',{})
    assert order.address['city']=='Glasgow'

def test_masked_address_cannot_import():
    order=parse_detail(DETAIL.replace('Test Buyer','T*** B***'),'7496165985360775303','576970938340776741',{'1729826906594384007':200})
    with pytest.raises(OrderProblem): order.validate()

def test_notifications_after_postcode_do_not_hide_a_complete_address():
    order=parse_detail(DETAIL+'\nYou have several products with low stock.',
        '7496165985360775303','576970938340776741',{'1729826906594384007':200})
    order.validate()
    assert order.address['zip']=='G52 3RZ'

def test_multiple_postcodes_in_address_region_require_review():
    with pytest.raises(OrderProblem):
        parse_detail(DETAIL+'\nSW1A 1AA','7496165985360775303','576970938340776741',{})

def test_flat_and_street_are_never_split_into_a_guessed_town():
    order=parse_detail(DETAIL.replace('1 Example Road, Glasgow','Flat 2, 10 High Street'),
                       '7496165985360775303','576970938340776741',{'1729826906594384007':200})
    order.validate()
    assert order.address['address1']=='Flat 2, 10 High Street'
    assert order.address['city']=='Glasgow'

def test_discount_mismatch_does_not_invent_allocation():
    with pytest.raises(OrderProblem):
        parse_detail(DETAIL.replace('£6.99 x 1','£7.99 x 1'),'7496165985360775303','576970938340776741',{'1729826906594384007':200})

def test_tracking_panel_requires_unique_values():
    assert parse_tracking('Basic info\nTracking ID\nTEST123\nShipping provider\nRoyal Mail\nDelivery option')=={'number':'TEST123','carrier':'Royal Mail'}
    with pytest.raises(OrderProblem): parse_tracking('Tracking ID\nTEST123\nTracking ID\nOTHER\nShipping provider\nRoyal Mail')


def test_expanded_three_item_order_ignores_only_the_collapse_control():
    items='''SKU ID: 1729753399730346119
Picky Bits Board
Medium Grooved 300mm / 200mm, Standard M&S
£16.99 x 1
Affiliate creator
SKU ID: 1729753399731525767
Picky Bits Board
Paddle Handle 340mm / 170mm, Standard M&S
£16.99 x 1
Affiliate creator
SKU ID: 1730020322086066311
Picky Bits Board
Wine Board 230mm / 150mm, Standard M&S
£11.99 x 1
Affiliate creator
Hide 3 items'''
    text=DETAIL.replace('SKU ID: 1729826906594384007\nPhoto slate\nSquare 100mm\n£6.99 x 1',items).replace('£6.99','£45.97').replace('1 item included','3 items included')
    order=parse_detail(text,'7496165985360775303','576970938340776741',{
        '1729753399730346119':700,'1729753399731525767':500,'1730020322086066311':500})
    order.validate()
    assert len(order.items)==3 and order.total=='45.97'
    assert [i['weight_grams'] for i in order.items]==[700,500,500]


def test_browser_expands_hidden_order_items_before_reading():
    from app.order_browser import TikTokBrowser
    text=['Show more items (3 in total)'];clicked=[]
    class Control:
        def is_displayed(self):return True
        def click(self):clicked.append(True);text[0]='SKU ID: 1\nSKU ID: 2\nSKU ID: 3\nHide 3 items'
    class Driver:
        def find_elements(self,*args):return [Control()]
    browser=TikTokBrowser('unused',lambda:{})
    browser.driver=Driver();browser.main_text=lambda:text[0]
    def wait(fn):assert fn()
    browser.wait=wait
    browser.expand_order_items()
    assert clicked==[True] and text[0].endswith('Hide 3 items')


def test_cancelled_search_uses_exact_candidate_ids_without_history_pagination():
    from app.order_browser import TikTokBrowser,ORIGIN
    calls=[];current=[''];first='11111111111';second='22222222222'
    browser=TikTokBrowser('unused',lambda:{})
    def navigate(url):
        calls.append(url)
        current[0]=first if first in url else second
    browser.navigate=navigate;browser.guard=lambda:None
    browser.main_text=lambda:'Back\n'+current[0]+'\n'+('Awaiting collection' if current[0]==first else 'Cancelled')
    def wait(fn):
        result=fn();assert result;return result
    browser.wait=wait
    assert browser.scan_cancelled_ids([first,second])==[second]
    assert calls==[ORIGIN+'/order/detail?order_no='+id+'&shop_region=GB' for id in [first,second]]
    assert browser.scan_cancelled_ids([])==[]
    assert len(calls)==2
