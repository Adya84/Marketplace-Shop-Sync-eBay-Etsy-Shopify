"""Visible Seller Centre pages only; no TikTok private endpoints or API keys.

Selectors are intentionally strict. A changed page stops a scan or creates a
review row instead of guessing recipient, price, carrier, or order identity.
"""
import re
import os
import threading
import time
from urllib.parse import urlparse, parse_qs
from .order_models import SourceOrder, OrderProblem, SignInRequired, money

ORIGIN='https://seller-uk.tiktok.com'


class ShopHeaderLoading(OrderProblem):
    """The SPA has not rendered its identity control yet."""
    pass

def browser_failure(exc):
    """Only static categories reach status text, never raw driver messages."""
    from selenium.common.exceptions import WebDriverException
    if isinstance(exc,WebDriverException):
        message=str(exc).lower()
        for code in ('ERR_CONNECTION_RESET','ERR_CONNECTION_CLOSED','ERR_CONNECTION_TIMED_OUT',
                     'ERR_TIMED_OUT','ERR_NETWORK_CHANGED','ERR_NAME_NOT_RESOLVED',
                     'ERR_INTERNET_DISCONNECTED','ERR_HTTP2_PROTOCOL_ERROR',
                     'ERR_QUIC_PROTOCOL_ERROR','ERR_EMPTY_RESPONSE','ERR_ABORTED','ERR_FAILED'):
            if ('net::'+code).lower() in message: return code
        if 'tab crashed' in message: return 'tab crashed'
        if any(value in message for value in ('invalid session id','disconnected','chrome not reachable')):
            return 'session disconnected'
    return type(exc).__name__

def lines(text):
    return [line.strip() for line in text.splitlines() if line.strip()]

def after(values,label):
    if values.count(label)!=1: raise OrderProblem('Source page layout requires review')
    i=values.index(label)
    if i+1>=len(values): raise OrderProblem('Source page is incomplete')
    return values[i+1]

def parse_tracking(text):
    values=lines(text)
    return {'number':after(values,'Tracking ID'),'carrier':after(values,'Shipping provider')}

def parse_detail(text,shop_id,order_id,weights):
    values=lines(text)
    if order_id not in values[:8]: raise OrderProblem('Source order identity does not match')
    statuses={'Awaiting packing','Awaiting shipment','Awaiting collection','In transit','Delivered','Completed','Cancelled','Unpaid'}
    status=next((v for v in values[:20] if v in statuses),None)
    if not status: raise OrderProblem('Source status could not be verified')
    if values.count('Shipping address')!=1 or values.count('What your customer paid')!=1:
        raise OrderProblem('Source address/payment layout requires review')
    payment=values[values.index('What your customer paid')+1:values.index('Customer details')]
    if 'What you earned' in payment: payment=payment[:payment.index('What you earned')]
    def amount(label):
        raw=after(payment,label)
        if not re.fullmatch(r'£[\d,]+\.\d{2}',raw): raise OrderProblem('Source amount requires review')
        return raw[1:].replace(',','')
    address_lines=values[values.index('Shipping address')+1:]
    instructions=''
    if 'Delivery instructions' in address_lines:
        boundary=address_lines.index('Delivery instructions')
        instructions=' '.join(address_lines[boundary+1:])
        address_lines=address_lines[:boundary]
    # Toast notifications may follow the address in the rendered page text.
    postcodes=[i for i,v in enumerate(address_lines) if re.fullmatch(
        r'[A-Z]{1,2}\d[A-Z\d]?\s?\d[A-Z]{2}|GIR\s?0AA',v,re.I)]
    if len(postcodes)!=1 or postcodes[0]<3:
        raise OrderProblem('Delivery address needs one unambiguous postcode')
    address_lines=address_lines[:postcodes[0]+1]
    name=address_lines[0].split(maxsplit=1)
    body=[v for v in address_lines[1:-2] if not v.startswith('(+') and '@' not in v]
    if not body or not address_lines[-2].endswith(',United Kingdom'):
        raise OrderProblem('Delivery street/city/country requires review')
    # A comma may separate a flat/street, not a post town. Preserve every
    # supplied street component and use TikTok's explicit district field.
    street=body[-1]; city=address_lines[-2].split(',')[0]
    address={'firstName':name[0], 'lastName':name[1] if len(name)>1 else '',
             'address1':', '.join([*body[:-1],street.strip()]),'city':city.strip(),
             'zip':address_lines[-1].upper(),'countryCode':'GB'}
    emails=[v for v in address_lines if '@' in v]
    if len(emails)>1: raise OrderProblem('Customer email is ambiguous')
    phones=[v for v in address_lines if v.startswith('(+')]
    if len(phones)==1:
        phone=re.sub(r'[()\s-]','',phones[0])
        if re.fullmatch(r'\+\d{8,15}',phone): address['phone']=phone
    items=[]
    block=[v for v in values[values.index('Current order')+1:values.index('Order history')]
           if v not in {'Seller-signed creator','Affiliate creator'}]
    # Seller Centre adds this control after the final expanded item.
    if block and re.fullmatch(r'Hide \d+ items',block[-1]):block.pop()
    pos=0
    while pos<len(block):
        match=re.fullmatch(r'SKU ID: (\d+)',block[pos])
        if not match: raise OrderProblem('Item layout requires review')
        end=next((i for i in range(pos+1,len(block)) if block[i].startswith('SKU ID: ')),len(block))
        item=block[pos+1:end]
        # Some listings show the merchant's SKU immediately before price.
        # The TikTok numeric SKU above remains the order's source identity.
        if len(item) in (3,4) and re.fullmatch(r'Seller SKU: .+',item[-2]):
            item=[*item[:-2],item[-1]]
        if len(item) not in (2,3): raise OrderProblem('Item title/options require review')
        price=re.fullmatch(r'£([\d,]+\.\d{2})\s*[x×]\s*(\d+)',item[-1])
        if not price: raise OrderProblem('Item price/quantity requires review')
        sku=match[1]
        items.append({'sku':sku,'title':item[0],'variant':item[1] if len(item)==3 else '',
                      'unit_price':price[1].replace(',',''),'quantity':int(price[2]),'weight_grams':weights.get(sku)})
        pos=end
    subtotal = money(amount('Item(s) subtotal after discounts'))
    visible_total = sum((money(item['unit_price']) * item['quantity'] for item in items), money('0.00'))
    if subtotal != visible_total:
        # TikTok can round the displayed unit price while retaining the exact
        # subtotal. Reconcile a penny on the uniquely identified multi-unit SKU.
        difference = subtotal - visible_total
        counts = [int(match[1]) for value in values
                  if (match := re.fullmatch(r'(?:1 parcel,\s*)?(\d+) items? included', value))]
        candidates=[index for index,item in enumerate(items) if item['quantity']>=2]
        if (len(candidates)!=1 or counts != [sum(item['quantity'] for item in items)]
                or abs(difference) != money('0.01')
                or money(items[candidates[0]]['unit_price']) + difference < 0):
            raise OrderProblem('Source item subtotal does not match the visible items; review before importing')
        index=candidates[0]
        item = items[index]
        adjusted_price = money(item['unit_price']) + difference
        items[index:index+1] = [dict(item, quantity=item['quantity'] - 1),
                               dict(item, quantity=1, unit_price=str(adjusted_price))]
    parcel=[re.match(r'(\d+) parcels?(?:, \d+ items? included)?$',v) for v in values]
    parcel=[m[1] for m in parcel if m]
    if parcel!=['1']: raise OrderProblem('Multiple or unknown parcels require review')
    return SourceOrder(str(shop_id),str(order_id),status,'GBP',amount('Total'),amount('Shipping fee after discounts'),
                       address,items,'Fulfilled by seller' in values,delivery_instructions=instructions,
                       email=emails[0] if emails else '')

class TikTokBrowser:
    def __init__(self,profile,settings,report=None,*,display=None):
        self.profile=str(profile); self.settings=settings; self.driver=None
        self.report=report or (lambda _:None)
        self.lock=threading.RLock()
        self.order_window=None
        self.listing_window=None
        self.display=display

    def select_order_window(self):
        """Give order navigation its own tab; never reuse a product form."""
        handles=getattr(self.driver,'window_handles',None)
        if handles is None: return
        current=self.driver.current_window_handle
        current_url=urlparse(self.driver.current_url)
        product=current_url.hostname=='seller-uk.tiktok.com' and current_url.path.startswith('/product/')
        if product:
            self.listing_window=current
            if self.order_window==current: self.order_window=None
        if self.order_window in handles and self.order_window!=self.listing_window:
            self.driver.switch_to.window(self.order_window)
            return
        for handle in handles:
            if handle==self.listing_window: continue
            self.driver.switch_to.window(handle)
            url=urlparse(self.driver.current_url)
            if (url.hostname=='seller-uk.tiktok.com' and url.path.startswith(('/order','/homepage'))) or self.driver.current_url=='about:blank':
                self.order_window=handle
                return
        self.driver.switch_to.new_window('tab')
        self.order_window=self.driver.current_window_handle

    def open_listing_editor(self):
        """Open the observed Seller Center editor in a dedicated browser tab."""
        with self.lock:
            self.start()
            handles=self.driver.window_handles
            if self.listing_window in handles:
                self.driver.switch_to.window(self.listing_window)
            else:
                self.driver.switch_to.new_window('tab')
                self.listing_window=self.driver.current_window_handle
            current=urlparse(self.driver.current_url)
            if current.hostname!='seller-uk.tiktok.com' or current.path!='/product/create':
                if current.hostname=='seller-uk.tiktok.com' and current.path.startswith('/product/') and current.path!='/product/manage':
                    raise OrderProblem('An existing TikTok product editor is open. Finish it before opening a new listing.')
                # Observed in the signed-in UK Seller Center, 2026-10-27.
                self.driver.get(ORIGIN+'/product/create?channel=manage&shop_region=GB')
            self.check_login()
            self.wait(lambda:any(element.is_displayed() for element in self.driver.find_elements('xpath',"//*[normalize-space(.)='Add product']")))
            self.guard()
            return {'page':'listing','ready':True}

    def navigate(self,url,refresh=False):
        """Retry only read-only page loads; never restart or replace the session."""
        from selenium.common.exceptions import WebDriverException, TimeoutException
        if urlparse(url).hostname!='seller-uk.tiktok.com':
            raise OrderProblem('Unsupported TikTok page destination')
        if urlparse(url).path.startswith(('/order','/homepage')):
            self.select_order_window()
        for attempt in range(3):
            try:
                if refresh: self.driver.refresh()
                else: self.driver.get(url)
                return
            except WebDriverException as exc:
                code=re.search(r'net::(ERR_[A-Z0-9_]+)',str(exc))
                retryable=code and code[1] in {
                    'ERR_CONNECTION_RESET','ERR_CONNECTION_CLOSED','ERR_CONNECTION_TIMED_OUT',
                    'ERR_TIMED_OUT','ERR_NETWORK_CHANGED','ERR_NAME_NOT_RESOLVED',
                    'ERR_INTERNET_DISCONNECTED','ERR_HTTP2_PROTOCOL_ERROR',
                    'ERR_QUIC_PROTOCOL_ERROR','ERR_EMPTY_RESPONSE','ERR_ABORTED','ERR_FAILED',
                    'ERR_HTTP_RESPONSE_CODE_FAILURE'}
                if not retryable and not isinstance(exc,TimeoutException): raise
                reason=code[1] if retryable else 'page-load timeout'
                if isinstance(exc,TimeoutException):
                    # Release the stalled navigation before another read-only
                    # load. Keep the same browser/profile and saved sign-in.
                    try: self.driver.execute_script('window.stop();')
                    except WebDriverException:
                        raise OrderProblem('TikTok timed-out page could not be stopped; next check will retry the browser connection.') from None
                if attempt==2:
                    raise OrderProblem(f'TikTok page load failed after 3 attempts ({reason}); next check will retry.') from None
                self.report(f'TikTok page load failed ({reason}); retrying {attempt+2} of 3…')
                time.sleep((2,5)[attempt])

    def refresh_idle(self):
        with self.lock:
            if not self.driver: return False
            self.select_order_window()
            self.check_login()
            url=self.driver.current_url
            if urlparse(url).hostname!='seller-uk.tiktok.com':
                raise OrderProblem('Sign in to TikTok in the browser panel')
            self.navigate(url,refresh=True)
            self.check_login()
            return True

    def start(self):
        with self.lock:
            if self.driver:
                from selenium.common.exceptions import WebDriverException
                from urllib3.exceptions import MaxRetryError, NewConnectionError, ReadTimeoutError, ProtocolError
                connection_errors=(WebDriverException,MaxRetryError,NewConnectionError,ReadTimeoutError,ProtocolError)
                try:
                    self.driver.execute_script('return 1')
                    return
                except connection_errors:
                    if self.listing_window is not None:
                        raise OrderProblem('Browser connection stopped with an open listing. Review the unsaved form before restarting Shop Sync.') from None
                    self.report('TikTok browser connection stopped; reopening the saved browser profile…')
                    old=self.driver
                    self.driver=None
                    try: old.quit()
                    except connection_errors: pass
            from selenium import webdriver
            from selenium.webdriver.chrome.service import Service
            options=webdriver.ChromeOptions()
            # TikTok is an SPA; our explicit content checks wait for order data.
            # Do not wait for every image/analytics resource before those checks.
            options.page_load_strategy='eager'
            options.binary_location='/usr/bin/chromium-browser'
            options.add_argument('--user-data-dir='+self.profile)
            options.add_argument('--window-size=1280,900')
            options.add_argument('--disable-dev-shm-usage')
            options.add_argument('--no-first-run')
            options.add_argument('--hide-crash-restore-bubble')
            options.add_argument('--restore-last-session')
            env={**os.environ,'DISPLAY':self.display} if self.display else None
            self.driver=webdriver.Chrome(service=Service('/usr/local/bin/shop-sync-chromedriver',env=env),options=options)
            self.driver.set_page_load_timeout(60)
            self.navigate(ORIGIN+'/homepage')

    def close(self):
        with self.lock:
            if self.driver:
                self.driver.quit(); self.driver=None

    def wait(self,fn):
        from selenium.webdriver.support.ui import WebDriverWait
        def ready(_):
            self.check_login()
            try: return fn()
            except ShopHeaderLoading: return False
        return WebDriverWait(self.driver,30).until(ready)

    def check_login(self):
        url=urlparse(self.driver.current_url)
        if url.hostname=='seller-uk-accounts.tiktok.com' or (
            url.hostname=='seller-uk.tiktok.com' and url.path.startswith('/account/login')):
            raise SignInRequired('TikTok sign-in expired; imports paused. Sign in in the browser panel, run a preview, then enable automatic imports.')

    def find_text(self,text,tag='*'):
        # Static selectors or validated labels; never interpolate order/customer data.
        from selenium.webdriver.common.by import By
        if "'" in text: raise OrderProblem('Unsupported selector label')
        return [e for e in self.driver.find_elements(By.XPATH,f"//{tag}[normalize-space(.)='{text}']") if e.is_displayed()]

    def click_text(self,text,tag='button'):
        matches=self.find_text(text,tag)
        if len(matches)!=1: raise OrderProblem('TikTok action is missing or ambiguous')
        matches[0].click()

    def guard(self):
        from selenium.webdriver.common.by import By
        self.check_login()
        config=self.settings()
        if urlparse(self.driver.current_url).hostname!='seller-uk.tiktok.com':
            raise OrderProblem('Sign in to TikTok in the browser panel')
        name=config['shop_name']
        if not name or not re.fullmatch(r'\d{5,30}',config['shop_id']):
            raise OrderProblem('Set the verified TikTok shop name and ID first')
        banner=self.driver.find_elements(By.CSS_SELECTOR,'header, [role=banner]')
        # TikTok's newer UK switcher uses a country/shop label instead of a
        # shop-logo image. Match that complete label, never a name substring.
        found=[];switcher_visible=False
        for region in banner:
            for e in region.find_elements(By.CSS_SELECTOR,'button, [role=button]'):
                if not e.is_displayed(): continue
                label=' '.join(e.text.split())
                if re.fullmatch(r'(?:GB )?United Kingdom \(.+\)',label): switcher_visible=True
                current=label in {f'United Kingdom ({name})',f'GB United Kingdom ({name})'}
                legacy=label==name and any(i.get_attribute('alt')==name for i in e.find_elements(By.CSS_SELECTOR,'img'))
                if current or legacy:
                    if e not in found: found.append(e)
        if not found and not switcher_visible:
            raise ShopHeaderLoading('TikTok login/shop identity requires review')
        if len(found)!=1: raise OrderProblem('TikTok login/shop identity requires review')

    def main_text(self):
        from selenium.webdriver.common.by import By
        self.guard()
        return self.driver.find_element(By.CSS_SELECTOR,'main, [role=main]').text

    def expand_order_items(self):
        from selenium.webdriver.common.by import By
        labels=[v for v in lines(self.main_text()) if re.fullmatch(r'Show more items \(\d+ in total\)',v)]
        if not labels:return
        if len(labels)!=1:raise OrderProblem('Multiple hidden item lists require review')
        label=labels[0]
        # Choose the innermost exact label, avoiding parent/child duplicate hits.
        matches=[e for e in self.driver.find_elements(By.XPATH,
            f"//*[normalize-space(.)='{label}' and not(*[normalize-space(.)='{label}'])]") if e.is_displayed()]
        if len(matches)!=1:raise OrderProblem('Hidden order items could not be expanded')
        matches[0].click()
        expected=int(re.search(r'\((\d+) in total\)',label)[1])
        def expanded():
            values=lines(self.main_text())
            return label not in values and sum(bool(re.fullmatch(r'SKU ID: \d+',v)) for v in values)==expected
        self.wait(expanded)

    def detail(self,order_id):
        with self.lock:
            if not re.fullmatch(r'\d{10,30}',order_id): raise OrderProblem('Invalid source order ID')
            self.navigate(ORIGIN+'/order/detail?order_no='+order_id+'&shop_region=GB')
            self.wait(lambda:order_id in self.main_text() and bool(re.search(
                r'(?:^|\n)(?:GIR\s?0AA|[A-Z]{1,2}\d[A-Z\d]?\s?\d[A-Z]{2})(?:\n|$)',self.main_text(),re.I)))
            self.expand_order_items()
            config=self.settings()
            order=parse_detail(self.main_text(),config['shop_id'],order_id,config['weights'])
            logistics=self.find_text('Logistics information','button')
            if len(logistics)>1: raise OrderProblem('Multiple parcels require manual review')
            if logistics:
                logistics[0].click()
                from selenium.webdriver.common.by import By
                dialog=self.wait(lambda:next((e for e in self.driver.find_elements(By.CSS_SELECTOR,'[role=dialog]') if e.is_displayed()),None))
                order.tracking=[parse_tracking(dialog.text)]
                self.click_text('Got it')
            return order

    def scan_ids(self):
        from selenium.common.exceptions import StaleElementReferenceException
        with self.lock:
            for attempt in range(3):
                try: return self._scan_ids()
                except StaleElementReferenceException:
                    if attempt==2:
                        raise OrderProblem('TikTok queue kept changing while loading; next check will retry.') from None
                    self.report(f'TikTok updated its queue; reading the fresh page (attempt {attempt+2} of 3)…')
                    time.sleep(1)

    def scan_cancelled_ids(self,order_ids=None):
        from selenium.common.exceptions import StaleElementReferenceException
        targets=None if order_ids is None else sorted(set(order_ids))
        if targets==[]:return []
        if targets is not None and any(not isinstance(id,str) or not re.fullmatch(r'\d{10,30}',id) for id in targets):
            raise OrderProblem('Invalid cancellation order ID')
        with self.lock:
            if targets is not None:
                result=[]
                statuses={'Awaiting packing','Awaiting shipment','Awaiting collection','In transit','Delivered','Completed','Cancelled','Unpaid'}
                for index,source_id in enumerate(targets,1):
                    self.report(f'Checking TikTok cancellation {index} of {len(targets)}...')
                    self.navigate(ORIGIN+'/order/detail?order_no='+source_id+'&shop_region=GB')
                    def status_ready():
                        self.guard()
                        values=lines(self.main_text())
                        if source_id not in values[:8]:return False
                        found=set(values[:20])&statuses
                        if len(found)>1:raise OrderProblem('TikTok cancellation status is ambiguous')
                        return next(iter(found)) if found else False
                    if self.wait(status_ready)=='Cancelled':result.append(source_id)
                return result
            for attempt in range(3):
                try:return self._scan_ids(cancelled=True)
                except StaleElementReferenceException:
                    if attempt==2:raise OrderProblem('TikTok cancelled queue kept changing; next scan will retry.') from None
                    time.sleep(1)

    def packing_option(self):
        from selenium.webdriver.common.by import By
        packing=[]
        for label in self.driver.find_elements(By.CSS_SELECTOR,'label'):
            if not label.is_displayed(): continue
            match=re.fullmatch(r'Awaiting packing\s*\(\s*(\d+)\s*\)',label.text.strip())
            if match and label.find_elements(By.CSS_SELECTOR,'input[type=radio]'):
                packing.append((label,int(match[1])))
        if len(packing)!=1: raise OrderProblem('Awaiting packing filter could not be verified')
        return packing[0]

    def _scan_ids(self,cancelled=False):
        from selenium.webdriver.common.by import By
        with self.lock:
            # Use the observed Seller Centre queue URL. Home-page card labels
            # can arrive as untranslated locale keys even after successful login.
            self.navigate(ORIGIN+('/order?shop_region=GB&tab=cancelled' if cancelled else '/order?order_status[]=1&selected_sort=1&shop_region=GB&tab=to_ship'))
            self.check_login()
            self.wait(lambda:bool(self.driver.find_elements(By.CSS_SELECTOR,'[role=tab]')))
            self.wait(lambda:self.guard() is None)
            # Home link can retain saved filters. Refuse filtered results until reset.
            tabs=[e for e in self.driver.find_elements(By.CSS_SELECTOR,'[role=tab]') if re.fullmatch(r'Cancelled\s*\d*' if cancelled else r'To ship\s*\d*',e.text.strip())]
            if len(tabs)!=1: raise OrderProblem('Order queue tab could not be verified')
            tabs[0].click()
            filters=[e for e in self.driver.find_elements(By.CSS_SELECTOR,'button') if re.fullmatch(r'Filter(?:\s*\(\d+\))?',e.text.strip())]
            if len(filters)!=1: raise OrderProblem('Order filters could not be verified')
            filters[0].click()
            self.wait(lambda:bool(self.find_text('Clear all','button')))
            self.click_text('Clear all')
            expected_count=None
            if not cancelled:
                label,expected_count=self.packing_option()
                label.click()
                # React can replace the clicked label immediately. Read its new
                # instance rather than dereferencing the pre-click DOM node.
                label,current_count=self.packing_option()
                if current_count!=expected_count:
                    raise OrderProblem('Awaiting packing queue changed; rescan required')
                if not label.find_elements(By.CSS_SELECTOR,'input[type=radio]')[0].is_selected():
                    raise OrderProblem('Awaiting packing filter was not selected')
            self.click_text('Apply')
            self.wait(lambda:not any(e.is_displayed() for e in self.driver.find_elements(By.CSS_SELECTOR,'[role=dialog]')))
            def page():
                self.guard()
                text=self.main_text()
                ids=[]
                for e in self.driver.find_elements(By.CSS_SELECTOR,'a[href*="/order/detail?order_no="]'):
                    if not e.is_displayed(): continue
                    row=e.find_element(By.XPATH,'ancestor::tr[1]')
                    if ('Cancelled' if cancelled else 'Awaiting packing') not in lines(row.text): return None
                    value=parse_qs(urlparse(e.get_attribute('href')).query).get('order_no',[''])[0]
                    if re.fullmatch(r'\d{10,30}',value) and value not in ids: ids.append(value)
                if not ids and not any(v in text for v in ('No orders','No data','No results')): return None
                return ids
            result=[]; seen=set()
            def ready_page():
                current=page()
                return (current,) if current is not None else False
            for _ in range(500):
                # Wrap empty pages so WebDriverWait does not treat [] as loading.
                ids=self.wait(ready_page)[0]
                if not ids and (cancelled or expected_count==0): return []
                signature=tuple(ids)
                if signature in seen: raise OrderProblem('Order pagination repeated; scan incomplete')
                seen.add(signature); result.extend(i for i in ids if i not in result)
                nexts=self.driver.find_elements(By.CSS_SELECTOR,'[aria-label="Next"]')
                if not nexts or len(nexts)!=1: raise OrderProblem('Order pagination could not be verified')
                nxt=nexts[0]
                if nxt.get_attribute('aria-disabled')=='true' or 'disabled' in (nxt.get_attribute('class') or ''):
                    if expected_count is not None and len(result)!=expected_count: raise OrderProblem('Awaiting packing queue changed; rescan required')
                    return result
                nxt.click()
                def changed_page():
                    current=page()
                    return current is not None and tuple(current)!=signature
                self.wait(changed_page)
            raise OrderProblem('Order pagination limit reached; scan incomplete')

    def open_tracking_form(self, order_id):
        from selenium.common.exceptions import StaleElementReferenceException, TimeoutException
        from selenium.webdriver.common.action_chains import ActionChains
        from selenium.webdriver.common.by import By
        from selenium.webdriver.common.keys import Keys
        from selenium.webdriver.support.ui import WebDriverWait

        self.navigate(ORIGIN+'/order?selected_sort=1&shop_region=GB&tab=to_ship')
        wait = WebDriverWait(self.driver, 8, ignored_exceptions=(StaleElementReferenceException, ShopHeaderLoading))

        def search_input(_):
            self.guard()
            fields = [field for field in self.driver.find_elements(
                By.CSS_SELECTOR, 'input[placeholder^="Search order ID"]') if field.is_displayed()]
            if len(fields) > 1:
                raise OrderProblem('TikTok order search is ambiguous')
            return fields[0] if fields else False

        def matching_row(_):
            self.guard()
            rows = []
            for link in self.driver.find_elements(By.CSS_SELECTOR, 'a[href*="/order/detail?order_no="]'):
                if not link.is_displayed():
                    continue
                if parse_qs(urlparse(link.get_attribute('href')).query).get('order_no') != [order_id]:
                    continue
                row = link.find_element(By.XPATH, 'ancestor::tr[1]')
                if row not in rows:
                    rows.append(row)
            if len(rows) > 1:
                raise OrderProblem('TikTok search returned more than one row for this order')
            return rows[0] if rows else False

        stage = 'show the order search field'
        try:
            # Reuse the current Seller Centre controls and search by the exact order ID.
            field = wait.until(search_input)
            field.clear()
            field.send_keys(order_id, Keys.ENTER)
            stage = 'find the exact order'
            row = wait.until(matching_row)
            row_lines = lines(row.text)
            if 'Awaiting packing' not in row_lines or 'Shipped from seller' not in row_lines:
                raise OrderProblem('TikTok order is not seller shipped and awaiting packing')
            self.driver.execute_script("arguments[0].scrollIntoView({block:'center'});", row)
            ActionChains(self.driver).move_to_element(row).perform()

            def tracking_action(driver):
                current = matching_row(driver)
                if not current:
                    return False
                matches = [element for element in current.find_elements(By.XPATH,
                    ".//*[normalize-space(.)='Add tracking info' and not(.//*[normalize-space(.)='Add tracking info'])]")
                    if element.is_displayed()]
                if len(matches) > 1:
                    raise OrderProblem('TikTok showed multiple tracking actions for this order')
                return matches[0] if matches else False

            stage = 'show Add tracking info on the exact order row'
            action = wait.until(tracking_action)
            handles = set(self.driver.window_handles)
            action.click()
            return handles
        except TimeoutException:
            raise OrderProblem(f'TikTok did not {stage}') from None

    def submit_tracking(self,order_id,carrier,number,*,before_submit):
        from selenium.webdriver.common.by import By

        with self.lock:
            order=self.detail(order_id)
            expected={'number':number,'carrier':carrier}
            if order.tracking:
                if order.tracking==[expected]: return expected
                raise OrderProblem('Existing TikTok tracking conflicts')
            order.validate()
            if order.status!='Awaiting packing' or not re.fullmatch(r'[A-Za-z0-9._/-]{4,50}',number):
                raise OrderProblem('Order or tracking number is not eligible for submission')
            handles=self.open_tracking_form(order_id)
            original=self.order_window

            def form_ready():
                new=set(self.driver.window_handles)-handles
                if len(new)>1:
                    raise OrderProblem('TikTok opened multiple windows')
                if new:
                    self.driver.switch_to.window(next(iter(new)))
                url=urlparse(self.driver.current_url)
                return url.hostname=='seller-uk.tiktok.com' and url.path=='/order/seller-shipping/confirm'

            def only(elements):
                visible=[element for element in elements if element.is_displayed()]
                if len(visible)!=1:
                    raise OrderProblem('TikTok tracking form layout could not be verified')
                return visible[0]

            try:
                self.wait(form_ready)
                self.wait(lambda:self.guard() is None)
                self.wait(lambda:self.find_text('Total parcels: 1'))
                field=only(self.driver.find_elements(By.CSS_SELECTOR,'input[placeholder="Enter tracking ID"]'))
                row=field.find_element(By.XPATH,'ancestor::tr[1]')
                if order_id not in lines(row.text) or field.get_attribute('value'):
                    raise OrderProblem('Tracking form order or existing tracking could not be verified')
                field.send_keys(number)
                provider=only(row.find_elements(By.CSS_SELECTOR,'[role="combobox"]'))
                provider.click()
                options=[element for element in self.driver.find_elements(By.CSS_SELECTOR,'[role="option"], label')
                         if element.is_displayed() and element.text.strip()==carrier]
                only(options).click()
                selected=provider.text.strip()
                values=[element.get_attribute('value') for element in provider.find_elements(By.CSS_SELECTOR,'input')]
                if carrier not in lines(selected) and carrier not in values:
                    raise OrderProblem('Selected shipping provider could not be verified')
                if field.get_attribute('value')!=number:
                    raise OrderProblem('Entered tracking number could not be verified')
                submit=only(self.find_text('Submit 1 parcel','button'))
                before_submit()
                submit.click()
                self.wait(lambda:urlparse(self.driver.current_url).path!='/order/seller-shipping/confirm'
                          or not self.find_text('Submit 1 parcel','button'))
            finally:
                current=self.driver.current_window_handle
                if current not in handles and original in self.driver.window_handles:
                    self.driver.close()
                    self.driver.switch_to.window(original)
            saved=self.detail(order_id)
            if saved.tracking != [expected]:
                raise OrderProblem('Submitted tracking could not be verified in TikTok')
            return expected
