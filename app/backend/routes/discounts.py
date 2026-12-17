"""Single promotion selection and exact deterministic paise allocations."""
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from routes.khata import KhataError, _money_paise

RULE_FIELDS = {
    'discount_type', 'discount_value', 'minimum_order_amount', 'maximum_discount_amount',
    'bundle_quantity', 'bundle_price', 'max_bundles_per_order',
}


def _rule_paise(value, *, allow_zero=False):
    amount = _money_paise(value, allow_zero=allow_zero)
    if Decimal(str(value)) * 100 != amount:
        raise KhataError('Discount amounts must have at most two decimal places')
    return amount


def rules(content):
    kind = content.get('discount_type')
    if kind is None:
        kind = 'none'
    if not isinstance(kind, str) or kind not in {'none', 'percentage', 'fixed', 'bundle_quantity_price'}:
        raise KhataError('discount_type must be none, percentage, fixed or bundle_quantity_price')
    value = content.get('discount_value')
    bundle_qty = None
    bundle_price = None
    max_bundles = None
    if kind == 'percentage':
        if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
            raise KhataError('Percentage must be a number from 0.01 to 100')
        try:
            percentage = Decimal(str(value))
            if not percentage.is_finite() or not 0 < percentage <= 100 or percentage != percentage.quantize(Decimal('0.01')):
                raise ValueError()
        except (InvalidOperation, ValueError):
            raise KhataError('Percentage must be from 0.01 to 100 with at most two decimal places') from None
        value = float(percentage)
    elif kind == 'fixed':
        if value in (None, ''):
            raise KhataError('Fixed discount amount in rupees must be greater than 0')
        try:
            value = _rule_paise(value) / 100
        except KhataError:
            raise KhataError('Fixed discount amount in rupees must be greater than 0 with at most two decimal places') from None
    elif kind == 'bundle_quantity_price':
        raw_bq = content.get('bundle_quantity')
        if isinstance(raw_bq, bool) or not isinstance(raw_bq, int) or raw_bq < 2:
            raise KhataError('bundle_quantity must be an integer >= 2')
        bundle_qty = raw_bq
        raw_bp = content.get('bundle_price')
        if raw_bp in (None, ''):
            raise KhataError('bundle_price in rupees is required')
        try:
            bundle_price = _rule_paise(raw_bp, allow_zero=True) / 100
        except KhataError:
            raise KhataError('bundle_price must be a non-negative amount with at most two decimal places') from None
        raw_mb = content.get('max_bundles_per_order')
        if raw_mb is not None:
            if isinstance(raw_mb, bool) or not isinstance(raw_mb, int) or raw_mb < 1:
                raise KhataError('max_bundles_per_order must be an integer >= 1')
            max_bundles = raw_mb
        value = bundle_price
    else:
        if value is not None and _rule_paise(value, allow_zero=True) != 0:
            raise KhataError('Advertising-only promotions cannot specify a discount value')
        value = 0
    minimum = _rule_paise(0 if content.get('minimum_order_amount') is None else content['minimum_order_amount'], allow_zero=True) / 100
    maximum = content.get('maximum_discount_amount')
    if maximum is not None:
        maximum = _rule_paise(maximum) / 100
    if kind == 'none':
        minimum, maximum = 0, None
    return {
        'discount_type': kind,
        'discount_value': value,
        'minimum_order_amount': minimum,
        'maximum_discount_amount': maximum,
        'bundle_quantity': bundle_qty,
        'bundle_price': bundle_price,
        'max_bundles_per_order': max_bundles,
    }


def allocate(lines, discount):
    """lines=(stable item ID, gross paise); no line receives more than its gross."""
    gross = sum(amount for _, amount in lines)
    if type(discount) is not int or not 0 <= discount <= gross:
        raise KhataError('Discount cannot exceed the order subtotal')
    if not gross:
        return {identifier: 0 for identifier, _ in lines}
    result = {identifier: discount * amount // gross for identifier, amount in lines}
    remainder = discount - sum(result.values())
    ranking = sorted(lines, key=lambda line: (-(discount * line[1] % gross), line[0]))
    for identifier, _ in ranking[:remainder]:
        result[identifier] += 1
    return result


def resolve_usage_limits(promotion):
    """Resolve per-customer and total campaign usage limits with legacy compatibility.

    Legacy documents that only define `usage_limit` (without `per_user_usage_limit`
    or `total_usage_limit`) treat `usage_limit` as `total_usage_limit`.
    """
    per_user = promotion.get('per_user_usage_limit')
    total = promotion.get('total_usage_limit')
    legacy_usage = promotion.get('usage_limit')
    if per_user is None and total is None and legacy_usage is not None:
        total = legacy_usage
    raw_used = promotion.get('total_used_count')
    if raw_used is None:
        raw_used = promotion.get('used_count')
    total_used = int(raw_used or 0)
    return per_user, total, total_used


def evaluate_promotion(
    snapshot_id,
    promotion,
    vendor_id,
    lines,
    now=None,
    *,
    customer_redemptions=0,
    is_new_customer=None,
    line_categories=None,
    line_quantities=None,
):
    """Evaluate a single promotion against (item_id, gross_paise) lines.

    Returns (eligible: bool, discount_paise: int, reason: str | None, normalized: dict | None, eligible_lines: list).
    """
    now = now or datetime.now(timezone.utc)
    target_type = promotion.get('target_type')
    is_platform = target_type == 'platform' or promotion.get('owner_role') == 'admin'
    if not is_platform and (promotion.get('vendor_id') != vendor_id or promotion.get('shop_id') != vendor_id):
        return False, 0, 'This offer is not valid for this business.', None, []
    if is_platform:
        eligible_shops = promotion.get('eligible_shop_ids') or []
        if eligible_shops and vendor_id not in eligible_shops:
            return False, 0, 'This campaign is not valid for this business.', None, []
    if promotion.get('disabled_by_admin'):
        return False, 0, 'This offer has been disabled.', None, []
    if promotion.get('status') != 'approved':
        return False, 0, 'This offer is not active yet.', None, []
    if promotion.get('is_paused'):
        return False, 0, 'This offer is currently paused.', None, []
    if (type(promotion.get('revision')) is not int
            or promotion.get('approved_revision') != promotion['revision']):
        return False, 0, 'This offer is pending approval.', None, []
    eligible_audience = promotion.get('eligible_audience') or 'all_customers'
    if eligible_audience == 'new_customers' and is_new_customer is False:
        return False, 0, 'This welcome offer is only for new customers.', None, []
    if eligible_audience == 'existing_customers' and is_new_customer is True:
        return False, 0, 'This offer is only for existing customers.', None, []
    per_user_limit, total_limit, total_used = resolve_usage_limits(promotion)
    customer_used = int(customer_redemptions or 0)
    if isinstance(per_user_limit, int) and per_user_limit > 0 and customer_used >= per_user_limit:
        return False, 0, 'You have reached your usage limit for this offer.', None, []
    if isinstance(total_limit, int) and total_limit > 0 and total_used >= total_limit:
        return False, 0, 'This offer has reached its usage limit.', None, []
    try:
        starts = datetime.fromisoformat(str(promotion['starts_at']).replace('Z', '+00:00'))
        ends = datetime.fromisoformat(str(promotion['ends_at']).replace('Z', '+00:00'))
    except (ValueError, TypeError, KeyError):
        return False, 0, 'This offer has invalid validity dates.', None, []
    if starts.tzinfo is None or ends.tzinfo is None:
        return False, 0, 'This offer has invalid validity dates.', None, []
    if now < starts:
        return False, 0, 'This offer has not started yet.', None, []
    if now >= ends:
        return False, 0, 'This offer has expired.', None, []
    try:
        funding_source = promotion.get('funding_source') or (
            'platform_funded' if is_platform else ('provider_funded' if target_type in {'provider', 'service'} else 'shop_funded')
        )
        normalized = {**rules(promotion), 'target_type': target_type,
                      'product_id': promotion.get('product_id'),
                      'service_id': promotion.get('service_id'),
                      'shop_id': vendor_id,
                      'promo_code': promotion.get('promo_code'),
                      'title': promotion.get('title'),
                      'funding_source': funding_source}
    except KhataError as exc:
        return False, 0, exc.detail, None, []
    if normalized['discount_type'] == 'none':
        return False, 0, 'Advertising-only offer has no checkout discount.', normalized, []
    if target_type in {'shop', 'provider'}:
        eligible = list(lines)
    elif target_type == 'platform':
        eligible_products = set(promotion.get('eligible_product_ids') or [])
        eligible_services = set(promotion.get('eligible_service_ids') or [])
        eligible_cats = {str(c).strip().lower() for c in (promotion.get('eligible_categories') or []) if str(c).strip()}
        eligible = []
        for line in lines:
            lid = line[0]
            if eligible_products and lid not in eligible_products:
                continue
            if eligible_services and lid not in eligible_services:
                continue
            if eligible_cats and line_categories is not None:
                cat = str(line_categories.get(lid) or '').strip().lower()
                if cat not in eligible_cats:
                    continue
            eligible.append(line)
        if not eligible:
            return False, 0, 'No items in your cart qualify for this campaign.', normalized, []
    elif target_type == 'product':
        eligible = [line for line in lines if line[0] == promotion.get('product_id')]
        if not eligible:
            target_name = promotion.get('target_name') or 'the promoted product'
            return False, 0, f'Add {target_name} to your cart to use this offer.', normalized, []
    elif target_type == 'service':
        eligible = [line for line in lines if line[0] == promotion.get('service_id')]
        if not eligible:
            target_name = promotion.get('target_name') or 'the promoted service'
            return False, 0, f'Select {target_name} to use this offer.', normalized, []
    else:
        return False, 0, 'Unsupported promotion target.', normalized, []
    gross = sum(amount for _, amount in eligible)
    min_paise = _money_paise(normalized['minimum_order_amount'], allow_zero=True)
    if not gross or gross < min_paise:
        shortfall = (min_paise - gross) / 100
        return False, 0, f'Add ₹{shortfall:.2f} more (min order ₹{min_paise / 100:.2f}).', normalized, eligible
    if normalized['discount_type'] == 'fixed':
        raw_discount = _money_paise(normalized['discount_value'])
    elif normalized['discount_type'] == 'bundle_quantity_price':
        bundle_qty = normalized.get('bundle_quantity') or 0
        bundle_price_paise = _money_paise(normalized.get('bundle_price'), allow_zero=True)
        qty_map = line_quantities or {}
        unit_prices_paise = []
        for lid, line_gross in eligible:
            q = int(qty_map.get(lid) or 0)
            if q <= 0:
                continue
            unit_p = line_gross // q
            rem = line_gross % q
            for idx in range(q):
                unit_prices_paise.append(unit_p + (1 if idx < rem else 0))
        total_qty = len(unit_prices_paise)
        if bundle_qty < 2 or total_qty < bundle_qty:
            need = max(0, bundle_qty - total_qty)
            return False, 0, f'Add {need} more item(s) to unlock this bundle offer.', normalized, eligible
        eligible_bundles = total_qty // bundle_qty
        if normalized.get('max_bundles_per_order') is not None:
            eligible_bundles = min(eligible_bundles, int(normalized['max_bundles_per_order']))
        if isinstance(per_user_limit, int) and per_user_limit > 0:
            remaining_user_offers = max(0, per_user_limit - customer_used)
            eligible_bundles = min(eligible_bundles, remaining_user_offers)
        if eligible_bundles <= 0:
            return False, 0, 'You have reached your usage limit for this offer.', normalized, eligible
        bundle_units = eligible_bundles * bundle_qty
        regular_bundle_paise = sum(unit_prices_paise[:bundle_units])
        raw_discount = max(0, regular_bundle_paise - (eligible_bundles * bundle_price_paise))
    else:
        raw_discount = int((Decimal(gross) * Decimal(str(normalized['discount_value'])) / 100).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
    cap_paise = _money_paise(normalized['maximum_discount_amount'], allow_zero=True) if normalized['maximum_discount_amount'] is not None else None
    discount = min(raw_discount, cap_paise) if cap_paise is not None else raw_discount
    cap_applied = bool(cap_paise is not None and raw_discount > cap_paise)
    discount = min(gross, discount)
    normalized['eligible_amount'] = gross / 100
    normalized['calculated_before_cap'] = raw_discount / 100
    normalized['discount_amount'] = discount / 100
    normalized['cap_applied'] = cap_applied
    if discount <= 0:
        return False, 0, 'Discount evaluates to ₹0.00.', normalized, eligible
    return True, discount, None, normalized, eligible


def best_promotion(snapshots, vendor_id, lines, now=None, *, include_coded=False, customer_redemptions_by_promo=None, is_new_customer=None, line_quantities=None):
    """Caller reads promotions inside the same stock/order transaction."""
    now = now or datetime.now(timezone.utc)
    choices = []
    redemptions_map = customer_redemptions_by_promo or {}
    for snapshot in snapshots:
        promotion = snapshot.to_dict() or {}
        if not include_coded and promotion.get('promo_code'):
            continue
        ok, discount, _, normalized, eligible = evaluate_promotion(
            snapshot.id,
            promotion,
            vendor_id,
            lines,
            now=now,
            customer_redemptions=redemptions_map.get(snapshot.id, 0),
            is_new_customer=is_new_customer,
            line_quantities=line_quantities,
        )
        if ok and discount:
            choices.append((discount, snapshot.id, promotion['revision'], normalized, eligible))
    if not choices:
        return {'amount_paise': 0, 'shares': {}, 'promotion_id': None, 'promotion_revision': None, 'promotion_rules': None}
    discount, identifier, revision, normalized, eligible = sorted(choices, key=lambda choice: (-choice[0], choice[1]))[0]
    return {'amount_paise': discount, 'shares': allocate(eligible, discount),
            'promotion_id': identifier, 'promotion_revision': revision, 'promotion_rules': normalized}
