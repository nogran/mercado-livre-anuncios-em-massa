"""After Mercado Libre creates the listings from the workbook: find them and finish them.

Mercado Libre publishes the bulk workbook without free shipping (even when the
workbook asks for it) and leaves optional attributes empty. These helpers find
the items a workbook created, by family title, and fix what the seller asks:

- ``find_items``: the seller's items whose family title is one of the titles.
- ``free_shipping``: turn the seller-paid free shipping on or off, skipping items already right.
- ``fill_attributes``: write attributes only where the item has no value.
- ``reorder_pictures``: change the picture order (e.g. size chart last), read back to confirm.
- ``manufacturing_time``: set the manufacturing time in days (0 removes it), read back to confirm.
- ``video_links``: one video upload link per family.
- ``stats``: visits and sales per item and per family (read only).
- ``quality``: what Mercado Libre says each listing still lacks to rank better (read only).
- ``join_promotion``: put items in a promotion they are candidates for, at a discount, read back.

Every change runs as a preview unless ``apply`` is true, never touches price
(``join_promotion`` sets only the promotion price, not the item price), stock or title, and repeating it is safe: an item already right is skipped.
Calls go one item at a time (Mercado Libre turned off ``/items?ids=``), in a
few threads with a reused connection.
"""
import threading
import time
from datetime import date, datetime, timezone
from decimal import ROUND_FLOOR, Decimal
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, Iterable, List, Optional
from urllib.parse import quote

import requests

from .exceptions import MarketplaceCredentialError, MarketplaceError
from .photos import _clean_error_detail

API = 'https://api.mercadolibre.com'
WORKERS = 8
VIDEO_UPLOAD = ('https://www.mercadolivre.com.br/video/creator/upload?item_id={item}&item_syi={item}'
                '&user_product_id={product}&user_product_syi={product}&origin=syi_dropdown')
_transport = None
_local = threading.local()


def bind_items_transport(transport):
    """Install the caller used instead of HTTPS: ``transport(method, url, headers=, json=, timeout=)``.

    Tests bind a fake. Production leaves this unset and uses a pooled session.
    """
    global _transport
    previous = _transport
    _transport = transport
    return previous


def _session() -> requests.Session:
    if not hasattr(_local, 'session'):
        from requests.adapters import HTTPAdapter
        from urllib3.util.retry import Retry
        session = requests.Session()
        session.mount('https://', HTTPAdapter(max_retries=Retry(
            total=6, connect=6, read=2, status=4, backoff_factor=0.5,
            status_forcelist=[429, 500, 502, 503, 504], allowed_methods=['GET', 'PUT'])))
        _local.session = session
    return _local.session


class ItemError(Exception):
    """One item could not be read or changed; the others go on."""


class MercadoLibre:
    """Seller API calls with one token. A rejected token stops everything; other errors are per item."""

    def __init__(self, token: str):
        token = (token or '').strip()
        if token.lower().startswith('bearer '):
            token = token[7:].strip()
        if not token:
            raise MarketplaceCredentialError('Mercado Libre access token is required.', 'ML_TOKEN_MISSING')
        self._headers = {'Authorization': f'Bearer {token}'}

    def call(self, method: str, path: str, body: Optional[Dict[str, Any]] = None) -> Any:
        caller = _transport or _session().request
        try:
            response = caller(method, API + path, headers=self._headers, json=body, timeout=(5, 30))
        except requests.RequestException as error:
            raise ItemError(f'Network error: {type(error).__name__}.') from error
        status = response.status_code
        if status == 401:
            raise MarketplaceCredentialError(
                'Mercado Libre access token rejected or expired (HTTP 401). Please renew the token.',
                'ML_TOKEN_INVALID')
        if status >= 400:
            raise ItemError(f'HTTP {status}.{_clean_error_detail(response.content)}')
        try:
            return response.json() if response.content else {}
        except ValueError as error:
            raise ItemError('Mercado Libre answered with something that is not JSON.') from error

    def item(self, item_id: str, attributes: str) -> Dict[str, Any]:
        return self.call('GET', f'/items/{quote(item_id)}?attributes={attributes}')

    def each(self, work: Callable[[str], Dict[str, Any]], ids: Iterable[str]) -> List[Dict[str, Any]]:
        """Run ``work`` per item in threads; an ItemError becomes ``{"id", "error"}`` for that item."""
        def safe(item_id: str) -> Dict[str, Any]:
            try:
                return work(item_id)
            except ItemError as error:
                return {'id': item_id, 'error': str(error)}
        ids = list(ids)
        with ThreadPoolExecutor(min(WORKERS, max(1, len(ids)))) as pool:
            return list(pool.map(safe, ids))


def clean_ids(item_ids: Iterable[Any]) -> List[str]:
    """Item ids without blanks or repeats, in the order given."""
    seen: List[str] = []
    for value in item_ids or []:
        text = str(value).strip().upper() if value is not None else ''
        if text and text not in seen:
            seen.append(text)
    if not seen:
        raise MarketplaceError('Pass at least one item id (e.g. "MLB1234567890").', 'ITEMS_MISSING')
    return seen


def _split(results: List[Dict[str, Any]]) -> Dict[str, List[Any]]:
    out: Dict[str, List[Any]] = {'changed': [], 'would_change': [], 'already': [], 'failed': []}
    for result in results:
        out[result.pop('state')].append(result if result.keys() - {'id'} else result['id'])
    return out


def default_terms(titles: List[str]) -> List[str]:
    """Search words when none are given: the first two words of each title, without repeats."""
    terms: List[str] = []
    for title in titles:
        words = ' '.join(title.split()[:2])
        if words and words.casefold() not in {t.casefold() for t in terms}:
            terms.append(words)
    return terms


def find_items(ml: MercadoLibre, titles: List[str], terms: Optional[List[str]] = None) -> Dict[str, Any]:
    """The seller's items whose family title matches one of ``titles`` (ignoring case).

    Mercado Libre changes the case of titles ("XP" becomes "Xp"), so the match ignores it.
    The search uses ``scan`` with ``scroll_id``, which goes past the 1,000 results that
    ``offset`` allows.
    """
    wanted = {t.strip().casefold(): t.strip() for t in titles if isinstance(t, str) and t.strip()}
    if not wanted:
        raise MarketplaceError('Pass at least one listing title.', 'TITLES_MISSING')
    terms = [t for t in (terms or default_terms(list(wanted.values()))) if t.strip()]
    seller = ml.call('GET', '/users/me').get('id')
    found: List[str] = []
    for term in terms:
        url = f'/users/{seller}/items/search?q={quote(term)}&search_type=scan&limit=100'
        page = ml.call('GET', url)
        while page.get('results'):
            found.extend(i for i in page['results'] if i not in found)
            page = ml.call('GET', f"{url}&scroll_id={quote(str(page.get('scroll_id', '')))}")

    def read(item_id: str) -> Dict[str, Any]:
        item = ml.item(item_id, 'id,family_name,status')
        return {'id': item_id, 'family_name': item.get('family_name') or '', 'status': item.get('status')}

    read_back = ml.each(read, sorted(found))
    failed = [r for r in read_back if 'error' in r]
    mine = [r for r in read_back if 'error' not in r and r['family_name'].casefold() in wanted]
    per_title = {title: 0 for title in wanted.values()}
    for item in mine:
        per_title[wanted[item['family_name'].casefold()]] += 1
    return {
        'items': mine,
        'item_ids': [r['id'] for r in mine],
        'per_title': per_title,
        'missing_titles': [t for t, n in per_title.items() if not n],
        'searched': terms,
        'scanned': len(found),
        'failed': failed,
    }


def free_shipping(ml: MercadoLibre, item_ids: List[str], apply: bool, enabled: bool = True) -> Dict[str, Any]:
    """Turn the seller-paid free shipping on (or off); with ``apply`` the change is read back to confirm."""
    def one(item_id: str) -> Dict[str, Any]:
        if bool(ml.item(item_id, 'id,shipping').get('shipping', {}).get('free_shipping')) == enabled:
            return {'id': item_id, 'state': 'already'}
        if not apply:
            return {'id': item_id, 'state': 'would_change'}
        ml.call('PUT', f'/items/{quote(item_id)}', {'shipping': {'free_shipping': enabled}})
        if bool(ml.item(item_id, 'id,shipping').get('shipping', {}).get('free_shipping')) != enabled:
            raise ItemError('Mercado Libre accepted the change but free shipping is still '
                            f"{'off' if enabled else 'on'}.")
        return {'id': item_id, 'state': 'changed'}
    return _finish(ml.each(lambda i: _state(one, i), item_ids), apply)


def fill_attributes(ml: MercadoLibre, item_ids: List[str], attributes: Dict[str, str],
                    apply: bool) -> Dict[str, Any]:
    """Write each attribute only where the item has no value; a filled attribute is never replaced."""
    wanted = {str(k).strip().upper(): str(v).strip() for k, v in (attributes or {}).items()
              if str(k).strip() and v is not None and str(v).strip()}
    if not wanted:
        raise MarketplaceError('Pass attributes as {"ATTRIBUTE_ID": "value"}.', 'ATTRIBUTES_MISSING')

    def empty(item_id: str) -> Dict[str, str]:
        item = ml.item(item_id, 'id,attributes')
        filled = {a.get('id') for a in item.get('attributes') or []
                  if isinstance(a, dict) and (a.get('value_name') or a.get('value_id'))}
        return {k: v for k, v in wanted.items() if k not in filled}

    def one(item_id: str) -> Dict[str, Any]:
        missing = empty(item_id)
        if not missing:
            return {'id': item_id, 'state': 'already'}
        if not apply:
            return {'id': item_id, 'state': 'would_change', 'attributes': sorted(missing)}
        ml.call('PUT', f'/items/{quote(item_id)}',
                {'attributes': [{'id': k, 'value_name': v} for k, v in missing.items()]})
        still = empty(item_id)
        if still:
            raise ItemError(f'Still empty after the change: {", ".join(sorted(still))}.')
        return {'id': item_id, 'state': 'changed', 'attributes': sorted(missing)}
    return _finish(ml.each(lambda i: _state(one, i), item_ids), apply)


PICTURE_RULES = ('last', 'cover', 'order')


def picture_rule(rule: Optional[str], picture_id: Optional[str] = None, position: Optional[int] = None,
                 order: Optional[List[str]] = None,
                 append: Optional[str] = None) -> Callable[[List[str]], List[str]]:
    """Check the rule once and return how it turns one item's picture ids into the new order.

    ``append`` (a picture already uploaded to the account) goes to the end of items without it,
    before the rule runs. The returned function raises ItemError when the rule does not fit the item.
    """
    rule = (rule or '').strip().lower() or None
    picture_id = str(picture_id).strip() if picture_id not in (None, '') else None
    append = str(append).strip() if append not in (None, '') else None
    if rule is None and append is None:
        raise MarketplaceError('Pass a rule ("last", "cover" or "order") or append.', 'RULE_MISSING')
    if rule is not None and rule not in PICTURE_RULES:
        raise MarketplaceError(f'Unknown rule "{rule}": use "last", "cover" or "order".', 'RULE_INVALID')
    if rule == 'last' and not picture_id:
        raise MarketplaceError('rule "last" needs picture_id: the picture to send to the end.', 'RULE_INVALID')
    if rule == 'cover' and (picture_id is None) == (position is None):
        raise MarketplaceError('rule "cover" needs picture_id or position (1 = current cover), not both.',
                               'RULE_INVALID')
    if rule == 'cover' and position is not None and (not isinstance(position, int) or position < 1):
        raise MarketplaceError('position counts from 1 (the current cover).', 'RULE_INVALID')
    wanted = [str(p).strip() for p in order or [] if str(p).strip()]
    if rule == 'order' and not wanted:
        raise MarketplaceError('rule "order" needs order: every picture id of the item, in the new order.',
                               'RULE_INVALID')
    if len(set(wanted)) != len(wanted):
        raise MarketplaceError('order repeats a picture id.', 'RULE_INVALID')

    def arrange(current: List[str]) -> List[str]:
        pictures = list(current)
        if append and append not in pictures:
            pictures.append(append)
        if rule == 'last':
            if picture_id not in pictures:
                raise ItemError(f'Picture {picture_id} is not on this item.')
            pictures = [p for p in pictures if p != picture_id] + [picture_id]
        elif rule == 'cover':
            if position is not None:
                if position > len(pictures):
                    raise ItemError(f'The item has {len(pictures)} pictures, no picture {position}.')
                chosen = pictures[position - 1]
            elif picture_id in pictures:
                chosen = picture_id
            else:
                raise ItemError(f'Picture {picture_id} is not on this item.')
            pictures = [chosen] + [p for p in pictures if p != chosen]
        elif rule == 'order':
            missing = [p for p in pictures if p not in wanted]
            extra = [p for p in wanted if p not in pictures]
            if missing or extra:
                parts = ([f'missing from order: {", ".join(missing)}'] if missing else []) + (
                    [f'not on the item: {", ".join(extra)}'] if extra else [])
                raise ItemError(f'order does not match the item pictures ({"; ".join(parts)}).')
            pictures = list(wanted)
        return pictures
    return arrange


def reorder_pictures(ml: MercadoLibre, item_ids: List[str], arrange: Callable[[List[str]], List[str]],
                     apply: bool) -> Dict[str, Any]:
    """Change the picture order of published items; with ``apply`` each one is read back to confirm.

    Only ``pictures`` is sent (by id), so price, stock and title stay as they are. An item counts
    as changed only when its pictures read back in exactly the new order.
    """
    def pictures(item_id: str) -> List[str]:
        item = ml.item(item_id, 'id,pictures,variations')
        if item.get('variations'):
            raise ItemError('The item has variations; their pictures are not reordered here.')
        return [str(p.get('id')) for p in item.get('pictures') or [] if isinstance(p, dict) and p.get('id')]

    def one(item_id: str) -> Dict[str, Any]:
        before = pictures(item_id)
        after = arrange(before)
        if after == before:
            return {'id': item_id, 'state': 'already'}
        if not apply:
            return {'id': item_id, 'state': 'would_change', 'before': before, 'after': after}
        ml.call('PUT', f'/items/{quote(item_id)}', {'pictures': [{'id': p} for p in after]})
        now = pictures(item_id)
        if now != after:
            raise ItemError(f'Mercado Libre accepted the change but the pictures read back as '
                            f'{", ".join(now) or "none"}, not in the new order.')
        return {'id': item_id, 'state': 'changed', 'before': before, 'after': after}
    return _finish(ml.each(lambda i: _state(one, i), item_ids), apply)


MANUFACTURING = 'MANUFACTURING_TIME'
MAX_MANUFACTURING_DAYS = 30


def manufacturing_days(days: Any) -> int:
    """Check the wanted manufacturing time once: whole days, 0 (removes it) to 30."""
    if isinstance(days, bool) or not isinstance(days, int) or not 0 <= days <= MAX_MANUFACTURING_DAYS:
        raise MarketplaceError(f'days must be a whole number from 0 (no manufacturing time) to '
                               f'{MAX_MANUFACTURING_DAYS}.', 'DAYS_INVALID')
    return days


def _term_days(term: Dict[str, Any]) -> int:
    """Days of a MANUFACTURING_TIME sale term ("2 dias" or its value_struct); 0 when empty."""
    number = (term.get('value_struct') or {}).get('number')
    if number is None:
        words = str(term.get('value_name') or '').split()
        number = words[0] if words else 0
    try:
        return int(float(number))
    except (TypeError, ValueError):
        raise ItemError(f'Unreadable manufacturing time "{term.get("value_name")}".')


def _term_body(term: Dict[str, Any]) -> Dict[str, Any]:
    """A sale term as Mercado Libre takes it back: the value id for lists, else the value name."""
    if term.get('value_id'):
        return {'id': term['id'], 'value_id': term['value_id']}
    return {'id': term['id'], 'value_name': term.get('value_name')}


def manufacturing_time(ml: MercadoLibre, item_ids: List[str], days: int, apply: bool) -> Dict[str, Any]:
    """Set the manufacturing time (``MANUFACTURING_TIME``, "Disponibilidade de estoque") in days.

    ``days`` 0 removes it. The other sale terms (warranty) are sent back as they are, so the
    PUT cannot drop them. Items in Mercado Libre Full are refused (they ship from stock).
    With ``apply`` each item is read back and counts as changed only if it shows the new days.
    """
    days = manufacturing_days(days)

    def read(item_id: str) -> Dict[str, Any]:
        return ml.item(item_id, 'id,sale_terms,shipping')

    def current(item: Dict[str, Any]) -> int:
        terms = [t for t in item.get('sale_terms') or [] if isinstance(t, dict) and t.get('id') == MANUFACTURING]
        return _term_days(terms[0]) if terms else 0

    def one(item_id: str) -> Dict[str, Any]:
        item = read(item_id)
        before = current(item)
        if before == days:
            return {'id': item_id, 'state': 'already'}
        if (item.get('shipping') or {}).get('logistic_type') == 'fulfillment':
            raise ItemError('The item is in Mercado Libre Full; it takes no manufacturing time.')
        if not apply:
            return {'id': item_id, 'state': 'would_change', 'before': before, 'after': days}
        terms = [_term_body(t) for t in item.get('sale_terms') or []
                 if isinstance(t, dict) and t.get('id') and t.get('id') != MANUFACTURING]
        terms.append({'id': MANUFACTURING, 'value_name': f'{days} dias' if days else None})
        ml.call('PUT', f'/items/{quote(item_id)}', {'sale_terms': terms})
        now = current(read(item_id))
        if now != days:
            raise ItemError(f'Mercado Libre accepted the change but the item reads back with {now} days, '
                            f'not {days}.')
        return {'id': item_id, 'state': 'changed', 'before': before, 'after': days}
    return _finish(ml.each(lambda i: _state(one, i), item_ids), apply)


def video_links(ml: MercadoLibre, item_ids: List[str]) -> Dict[str, Any]:
    """One video upload link per family title (the lowest item id of the family)."""
    def read(item_id: str) -> Dict[str, Any]:
        item = ml.item(item_id, 'id,family_name,user_product_id')
        return {'id': item_id, 'family_name': item.get('family_name') or item_id,
                'user_product_id': item.get('user_product_id')}

    read_back = ml.each(read, sorted(item_ids))
    links: Dict[str, Dict[str, str]] = {}
    for item in read_back:
        if 'error' in item or not item['user_product_id'] or item['family_name'] in links:
            continue
        links[item['family_name']] = {
            'item_id': item['id'],
            'url': VIDEO_UPLOAD.format(item=quote(item['id']), product=quote(str(item['user_product_id']))),
        }
    return {
        'links': [{'family_name': name, **link} for name, link in links.items()],
        'failed': [r for r in read_back if 'error' in r],
    }


MAX_DAYS = 90


def stats(ml: MercadoLibre, item_ids: List[str], days: int = 30) -> Dict[str, Any]:
    """Status, sales, age and visits (last ``days`` and last 7) per item, summed per family title.

    Two calls per item: Mercado Libre answers visits for one item at a time. Read only.
    """
    if not isinstance(days, int) or not 1 <= days <= MAX_DAYS:
        raise MarketplaceError(f'days must be a whole number from 1 to {MAX_DAYS}.', 'DAYS_INVALID')
    today = datetime.now(timezone.utc).date()

    def read(item_id: str) -> Dict[str, Any]:
        item = ml.item(item_id, 'id,family_name,status,sold_quantity,date_created')
        visits = ml.call('GET', f'/items/{quote(item_id)}/visits/time_window?last={days}&unit=day')
        per_day = {}
        for entry in visits.get('results') or []:
            try:
                per_day[date.fromisoformat(str(entry.get('date', ''))[:10])] = int(entry.get('total') or 0)
            except ValueError:
                continue
        created = str(item.get('date_created') or '')[:10]
        return {
            'id': item_id,
            'family_name': item.get('family_name') or item_id,
            'status': item.get('status'),
            'sold': int(item.get('sold_quantity') or 0),
            'visits': int(visits.get('total_visits') or sum(per_day.values())),
            'visits_7d': sum(v for d, v in per_day.items() if (today - d).days < 7),
            'age_days': (today - date.fromisoformat(created)).days if created else None,
        }

    read_back = ml.each(read, item_ids)
    rows = [r for r in read_back if 'error' not in r]
    families: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        family = families.setdefault(row['family_name'], {
            'family_name': row['family_name'], 'items': 0, 'active': 0, 'sold': 0, 'visits': 0,
            'visits_7d': 0, 'age_days': None})
        family['items'] += 1
        family['active'] += row['status'] == 'active'
        for key in ('sold', 'visits', 'visits_7d'):
            family[key] += row[key]
        if row['age_days'] is not None:
            family['age_days'] = max(family['age_days'] or 0, row['age_days'])
    return {
        'days': days,
        'items': rows,
        'families': sorted(families.values(), key=lambda f: (-f['visits'], f['family_name'])),
        'failed': [r for r in read_back if 'error' in r],
    }


def active_items(ml: MercadoLibre) -> List[str]:
    """Every active item of the seller, through ``scan`` (past the 1,000 that ``offset`` allows)."""
    seller = ml.call('GET', '/users/me').get('id')
    url = f'/users/{seller}/items/search?status=active&search_type=scan&limit=100'
    found: List[str] = []
    page = ml.call('GET', url)
    while page.get('results'):
        found.extend(i for i in page['results'] if i not in found)
        page = ml.call('GET', f"{url}&scroll_id={quote(str(page.get('scroll_id', '')))}")
    return found


def _rule_text(text: Any) -> Optional[str]:
    return text if isinstance(text, str) and text.strip() else None


def quality(ml: MercadoLibre, item_ids: List[str], ignore_rules: Optional[List[str]] = None) -> Dict[str, Any]:
    """Score, level and the rules each item still misses, from ``/item/{id}/performance``.

    Rules come grouped by rule key, most items first, with the families they hit. Rules in
    ``ignore_rules`` (e.g. a manufacturing time the seller keeps on purpose) are only counted.
    Two calls per item (performance and family name). Read only.
    """
    ignore = {str(r).strip().upper() for r in ignore_rules or [] if str(r).strip()}

    def read(item_id: str) -> Dict[str, Any]:
        perf = ml.call('GET', f'/item/{quote(item_id)}/performance')
        missing, ignored = [], []
        for bucket in perf.get('buckets') or []:
            for variable in bucket.get('variables') or []:
                for rule in variable.get('rules') or []:
                    if not isinstance(rule, dict) or rule.get('status') == 'COMPLETED' or not rule.get('key'):
                        continue
                    entry = {'rule': rule['key'], 'mode': rule.get('mode'),
                             'title': _rule_text(variable.get('title')),
                             'text': _rule_text((rule.get('wordings') or {}).get('title'))}
                    (ignored if rule['key'].upper() in ignore else missing).append(entry)
        family = ml.item(item_id, 'id,family_name,title')
        return {'id': item_id, 'family_name': family.get('family_name') or family.get('title') or item_id,
                'score': perf.get('score'), 'level': perf.get('level'),
                'missing': missing, 'ignored': [e['rule'] for e in ignored]}

    read_back = ml.each(read, item_ids)
    rows = [r for r in read_back if 'error' not in r]
    rules: Dict[str, Dict[str, Any]] = {}
    ignored: Dict[str, int] = {}
    levels: Dict[str, int] = {}
    for row in rows:
        levels[str(row['level'])] = levels.get(str(row['level']), 0) + 1
        for key in row['ignored']:
            ignored[key] = ignored.get(key, 0) + 1
        for entry in row['missing']:
            rule = rules.setdefault(entry['rule'], {**entry, 'items': 0, 'item_ids': [], 'families': {}})
            rule['items'] += 1
            rule['item_ids'].append(row['id'])
            rule['families'][row['family_name']] = rule['families'].get(row['family_name'], 0) + 1
        row['missing'] = [e['rule'] for e in row['missing']]
    for rule in rules.values():
        rule['families'] = [{'family_name': n, 'items': c} for n, c in
                            sorted(rule['families'].items(), key=lambda kv: (-kv[1], kv[0]))]
    scores = sorted(r['score'] for r in rows if isinstance(r['score'], (int, float)))
    return {
        'total': len(item_ids),
        'levels': levels,
        'score': {'min': scores[0], 'median': scores[len(scores) // 2], 'max': scores[-1]} if scores else None,
        'rules': sorted(rules.values(), key=lambda r: (-r['items'], r['rule'])),
        'ignored': ignored,
        'items': rows,
        'failed': [r for r in read_back if 'error' in r],
    }


PROMOTION_TYPES = ('DEAL', 'SELLER_CAMPAIGN')
JOINED = ('started', 'pending')
READ_BACK_TRIES = 3
READ_BACK_WAIT = 2.0


def discount_percent(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 1 <= value <= 80:
        raise MarketplaceError('discount_percent must be a number from 1 to 80.', 'DISCOUNT_INVALID')
    return float(value)


def join_promotion(ml: MercadoLibre, item_ids: List[str], promotion_id: str, discount: float,
                   apply: bool) -> Dict[str, Any]:
    """Join items to ``promotion_id`` with the promotion price ``discount`` percent below the item price.

    Only promotions the item is a candidate for, of the types in ``PROMOTION_TYPES``. An item already
    in another running promotion (e.g. its own discount) is refused, so that one is never replaced
    by accident. The item price itself is not changed. With ``apply`` the promotion is read back (Mercado Libre can take
    a few seconds to show it); one still showing as candidate goes to ``changed`` with
    ``read_back: "pending"``.
    """
    promotion_id = (promotion_id or '').strip()
    if not promotion_id:
        raise MarketplaceError('Pass the promotion id (e.g. "P-MLB12345678").', 'PROMOTION_MISSING')
    discount = discount_percent(discount)
    path_of = lambda item_id: f'/seller-promotions/items/{quote(item_id)}?app_version=v2'  # noqa: E731

    def promotions(item_id: str) -> List[Dict[str, Any]]:
        for attempt in range(2):  # this endpoint sometimes answers a passing 409
            try:
                found = ml.call('GET', path_of(item_id))
                break
            except ItemError as error:
                if attempt or not str(error).startswith('HTTP 409'):
                    raise
        return [p for p in found if isinstance(p, dict)] if isinstance(found, list) else []

    def entry(item_id: str) -> Optional[Dict[str, Any]]:
        return next((p for p in promotions(item_id) if p.get('id') == promotion_id), None)

    def one(item_id: str) -> Dict[str, Any]:
        found = promotions(item_id)
        promo = next((p for p in found if p.get('id') == promotion_id), None)
        if not promo:
            raise ItemError(f'The item is not a candidate for {promotion_id}.')
        status = str(promo.get('status') or '')
        if status in JOINED:
            return {'id': item_id, 'state': 'already'}
        if status != 'candidate':
            raise ItemError(f'The item is "{status}" in {promotion_id}; only candidates can join.')
        other = next((p for p in found if p is not promo and p.get('status') in JOINED), None)
        if other:
            raise ItemError(f"The item is already in another promotion ({other.get('type')} at "
                            f"{other.get('price')}); joining could replace it. Left untouched.")
        kind = str(promo.get('type') or '')
        if kind not in PROMOTION_TYPES:
            raise ItemError(f'Promotion type {kind} is not supported here (only {", ".join(PROMOTION_TYPES)}).')
        item = ml.item(item_id, 'id,price,original_price')
        base = item.get('original_price') or item.get('price')
        if not isinstance(base, (int, float)) or base <= 0:
            raise ItemError('The item has no price to discount from.')
        # rounded down to the cent: the promotion's top price is the cut itself rounded down, so
        # rounding half up (63.70 at 5% -> 60.52) lands a cent above what it accepts (60.51)
        deal = float((Decimal(str(base)) * (100 - Decimal(str(discount))) / 100)
                     .quantize(Decimal('0.01'), rounding=ROUND_FLOOR))
        low, high = promo.get('min_discounted_price'), promo.get('max_discounted_price')
        if isinstance(high, (int, float)) and 0 < high < deal <= high + 0.01:
            deal = high  # the top price is a cent under an exact cut (63.80 at 5% is 60.61, top 60.60)
        if isinstance(low, (int, float)) and low > 0 and deal < low or \
                isinstance(high, (int, float)) and high > 0 and deal > high:
            raise ItemError(f'{deal} is outside the price this promotion allows ({low} to {high}).')
        change = {'id': item_id, 'promotion': promotion_id, 'type': kind, 'price': base, 'deal_price': deal}
        if not apply:
            return {**change, 'state': 'would_change'}
        ml.call('POST', path_of(item_id), {'promotion_id': promotion_id, 'promotion_type': kind, 'deal_price': deal})
        for attempt in range(READ_BACK_TRIES):
            promo = entry(item_id) or {}
            if promo.get('status') in JOINED:
                return {**change, 'state': 'changed', 'read_back': 'confirmed'}
            if attempt + 1 < READ_BACK_TRIES:
                time.sleep(READ_BACK_WAIT)
        return {**change, 'state': 'changed', 'read_back': 'pending'}
    return _finish(ml.each(lambda i: _state(one, i), item_ids), apply)


def _state(work: Callable[[str], Dict[str, Any]], item_id: str) -> Dict[str, Any]:
    try:
        return work(item_id)
    except ItemError as error:
        return {'id': item_id, 'state': 'failed', 'error': str(error)}


def _finish(results: List[Dict[str, Any]], apply: bool) -> Dict[str, Any]:
    for result in results:  # an error raised by each() itself has no state yet
        result.setdefault('state', 'failed')
    split = _split(results)
    return {'applied': apply, 'total': len(results), **split,
            'counts': {key: len(value) for key, value in split.items()}}
