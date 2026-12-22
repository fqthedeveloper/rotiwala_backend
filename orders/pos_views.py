import logging
import re
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import CustomerProfile, User
from delivery.models import WalkInTokenCounter, get_business_date
from discounts.coupon_models import Coupon
from menu.models import MenuItem, MenuItemVariant
from orders.models import Order, OrderItem
from orders.token_utils import assign_walkin_token
from orders.utils import generate_walkin_order_number
from orders.websocket import send_order_update
from shops.models import Shop
from whatsapp.services import WhatsAppService

logger = logging.getLogger(__name__)


def _gen_customer_code():
    now = timezone.localtime()
    return f"RK{str(now.year)[-2:]}{str(now.month).zfill(2)}"


def _clean_phone_10(phone):
    if not phone:
        return ""
    digits = re.sub(r"\D", "", str(phone))
    if len(digits) > 10 and digits.startswith("91"):
        digits = digits[-10:]
    return digits[-10:] if len(digits) >= 10 else digits


def _to_decimal(val, default=Decimal("0.00")):
    try:
        if val is None or val == "":
            return default
        return Decimal(str(val))
    except (InvalidOperation, ValueError, TypeError):
        return default


def _get_pos_shop(request):
    if request.user.role == "super_admin":
        shop_id = request.GET.get("shop_id") or request.data.get("shop_id")
        if shop_id:
            return Shop.objects.filter(id=shop_id).first()
        return Shop.objects.first()
    return getattr(request.user, "staff_shop", None)


def _peek_next_token(shop):
    business_date = get_business_date()
    counter = WalkInTokenCounter.objects.filter(
        shop=shop,
        business_date=business_date,
    ).first()
    next_num = (counter.last_token if counter else 0) + 1
    return next_num


def _serialize_contact(user, profile=None):
    if profile is None:
        profile = getattr(user, "customerprofile", None)
    code = (profile.customer_code if profile and profile.customer_code else "") or _gen_customer_code()
    is_fav = bool(profile.is_favorite) if profile else False
    full_name = f"{user.first_name} {user.last_name}".strip() or user.first_name or "Walk-In Customer"
    clean_ph = _clean_phone_10(user.phone)
    return {
        "id": user.id,
        "name": full_name,
        "phone": clean_ph,
        "full_phone": user.phone or "",
        "code": code,
        "isFav": is_fav,
        "trust_score": profile.trust_score if profile else 100,
        "total_orders": profile.total_orders if profile else 0,
    }


def _parse_item_name_and_variant(item_name, variant_obj=None):
    if variant_obj and getattr(variant_obj, "name", None):
        raw = item_name or ""
        suffix = f" ({variant_obj.name})"
        base = raw[:-len(suffix)] if raw.endswith(suffix) else raw
        return base.strip() or raw, variant_obj.name
    m = re.match(r"^(.*?)\s*\(([^()]+)\)$", (item_name or "").strip())
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return (item_name or "").strip(), ""


def _serialize_pos_order(order):
    local_dt = timezone.localtime(order.ordered_at) if order.ordered_at else timezone.localtime()
    time_str = local_dt.strftime("%I:%M %p")

    if order.status == "cancelled":
        pos_status = "CANCELLED"
    elif getattr(order, "is_held", False):
        pos_status = "HELD"
    else:
        pos_status = "COMPLETED"

    token_raw = order.token_number or ""
    token_num = int(token_raw) if token_raw.isdigit() else (token_raw or order.id)

    items = []
    for oi in order.items.select_related("menu_item", "variant").all():
        base_name, var_label = _parse_item_name_and_variant(oi.item_name, oi.variant)
        qty = max(1, int(oi.quantity or 1))
        unit_price = float(oi.custom_rate) if oi.custom_rate is not None else round(float(oi.final_price or oi.total_price or 0) / qty, 2)
        orig_unit = round(float(oi.original_price or oi.final_price or 0) / qty, 2)
        # Keep clean integers if whole rupee
        if unit_price.is_integer():
            unit_price = int(unit_price)
        if orig_unit.is_integer():
            orig_unit = int(orig_unit)

        item_id = oi.menu_item_id or f"custom_{oi.id}"
        var_id = oi.variant_id or "std"
        items.append({
            "key": f"{item_id}__{var_id}",
            "orderItemId": oi.id,
            "itemId": item_id,
            "variantId": var_id,
            "name": base_name,
            "variantLabel": var_label,
            "origPrice": orig_unit,
            "price": unit_price,
            "qty": qty,
            "note": oi.note or "",
        })

    parts = order.payment_parts if isinstance(order.payment_parts, dict) else {}
    normalized_parts = {
        "cash": float(parts.get("cash", 0) or 0),
        "upi": float(parts.get("upi", 0) or 0),
        "credit": float(parts.get("credit", 0) or 0),
        "pending": float(parts.get("pending", 0) or 0),
    }

    subtotal = float(order.original_amount or order.total_amount or 0)
    discount_amt = float(order.discount_amount or 0)
    total = float(order.total_amount or 0)

    def _clean_num(n):
        return int(n) if float(n).is_integer() else round(float(n), 2)

    prep_time_raw = (order.prep_time or "").strip()
    is_later = order.pickup_type == "scheduled" or (prep_time_raw and prep_time_raw.upper() != "NOW")

    cust_name = (order.customer_name or "").strip()
    if cust_name.lower() in ("walk-in customer", "walk-in"):
        cust_name = ""
    cust_phone = _clean_phone_10(order.customer_phone or "")

    return {
        "id": order.id,
        "orderNumber": order.order_number,
        "token": token_num,
        "tokenDisplay": token_raw or str(order.id),
        "status": pos_status,
        "dbStatus": order.status,
        "orderType": "CALL" if order.order_taking_method == "call" else "WALK_IN",
        "timing": "LATER" if is_later else "NOW",
        "prepTime": prep_time_raw if is_later and prep_time_raw.upper() != "NOW" else "",
        "customer": {
            "name": cust_name,
            "phone": cust_phone,
        },
        "items": items,
        "commonNote": order.notes or "",
        "discount": {
            "type": order.discount_type or "none",
            "value": _clean_num(order.discount_value or 0),
            "code": order.coupon_code or "",
        },
        "payMode": (order.payment_method or "cash").upper(),
        "paymentStatus": order.payment_status,
        "parts": {k: _clean_num(v) for k, v in normalized_parts.items()},
        "subtotal": _clean_num(subtotal),
        "discountAmt": _clean_num(discount_amt),
        "total": _clean_num(total),
        "timeStr": time_str,
        "cancelReason": order.rejection_reason or "",
        "orderedAt": order.ordered_at.isoformat() if order.ordered_at else None,
    }


class WalkInPOSMetaView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        if request.user.role not in ["manager", "preparing_staff", "super_admin"]:
            return Response({"error": "Permission denied"}, status=status.HTTP_403_FORBIDDEN)

        shop = _get_pos_shop(request)
        if not shop:
            return Response({"error": "Shop not assigned"}, status=status.HTTP_400_BAD_REQUEST)

        now = timezone.now()
        coupons_qs = Coupon.objects.filter(
            shop=shop,
            status="active",
            start_date__lte=now,
            end_date__gte=now,
        ).order_by("code")

        coupons = []
        for cp in coupons_qs:
            c_type = "percent" if cp.discount_type == "percentage" else "flat"
            val = float(cp.value)
            coupons.append({
                "id": cp.id,
                "code": cp.code.upper(),
                "name": cp.name,
                "type": c_type,
                "value": int(val) if val.is_integer() else val,
                "min_order": float(cp.minimum_order_amount or 0),
                "max_discount": float(cp.maximum_discount_amount) if cp.maximum_discount_amount is not None else None,
            })

        qr_url = None
        if getattr(shop, "upi_qr_image", None):
            try:
                qr_url = request.build_absolute_uri(shop.upi_qr_image.url)
            except Exception:
                qr_url = None

        next_token = _peek_next_token(shop)

        return Response({
            "next_token": next_token,
            "next_token_display": str(next_token),
            "shop": {
                "id": shop.id,
                "name": shop.name,
                "phone": getattr(shop, "phone", "") or "",
                "address": getattr(shop, "address", "") or "",
                "upi_id": getattr(shop, "upi_id", "") or "",
                "upi_qr_url": qr_url,
            },
            "coupons": coupons,
        })


class WalkInPOSContactsView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        if request.user.role not in ["manager", "preparing_staff", "super_admin"]:
            return Response({"error": "Permission denied"}, status=status.HTTP_403_FORBIDDEN)

        q = (request.GET.get("q") or "").strip()
        tab = (request.GET.get("tab") or "ALL").upper()

        qs = (
            User.objects.filter(role="customer")
            .select_related("customerprofile")
            .order_by("-customerprofile__is_favorite", "-created_at")
        )

        if tab == "FAV":
            qs = qs.filter(customerprofile__is_favorite=True)

        if q:
            digits = re.sub(r"\D", "", q)
            cond = Q(first_name__icontains=q) | Q(last_name__icontains=q) | Q(phone__icontains=q)
            if digits:
                cond |= Q(phone__icontains=digits)
            qs = qs.filter(cond)

        contacts = []
        for u in qs[:200]:
            profile = getattr(u, "customerprofile", None)
            contacts.append(_serialize_contact(u, profile))

        total_count = User.objects.filter(role="customer").count()
        fav_count = User.objects.filter(role="customer", customerprofile__is_favorite=True).count()

        return Response({
            "contacts": contacts,
            "total_count": total_count,
            "fav_count": fav_count,
        })

    def post(self, request):
        if request.user.role not in ["manager", "preparing_staff", "super_admin"]:
            return Response({"error": "Permission denied"}, status=status.HTTP_403_FORBIDDEN)

        raw_phone = str(request.data.get("phone") or "").strip()
        name = str(request.data.get("name") or "").strip()
        is_fav = request.data.get("is_fav", None)

        clean_ph = _clean_phone_10(raw_phone)
        if len(clean_ph) != 10 or not clean_ph.isdigit():
            return Response({"error": "Enter a valid 10-digit mobile number"}, status=status.HTTP_400_BAD_REQUEST)
        if not name:
            return Response({"error": "Enter customer name"}, status=status.HTTP_400_BAD_REQUEST)

        from orders.views import get_or_create_customer
        customer, created = get_or_create_customer(clean_ph, name)
        if not customer:
            return Response({"error": "Unable to save customer"}, status=status.HTTP_400_BAD_REQUEST)

        if name and (created or not customer.first_name or customer.first_name.lower() == "walk-in customer"):
            customer.first_name = name
            customer.save(update_fields=["first_name"])

        profile, _ = CustomerProfile.objects.get_or_create(
            user=customer,
            defaults={
                "trust_score": 100,
                "total_orders": 0,
                "customer_code": _gen_customer_code(),
                "is_favorite": bool(is_fav) if is_fav is not None else False,
            },
        )
        updated_fields = []
        if not profile.customer_code:
            profile.customer_code = _gen_customer_code()
            updated_fields.append("customer_code")
        if is_fav is not None and profile.is_favorite != bool(is_fav):
            profile.is_favorite = bool(is_fav)
            updated_fields.append("is_favorite")
        if updated_fields:
            profile.save(update_fields=updated_fields)

        if created and customer.phone:
            try:
                WhatsAppService.send_welcome(
                    phone=customer.phone,
                    customer_name=customer.first_name or "Customer",
                )
            except Exception as exc:
                logger.warning(f"POS Welcome WhatsApp failed for {customer.phone}: {exc}")

        return Response({
            "success": True,
            "created": created,
            "contact": _serialize_contact(customer, profile),
        }, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)


class WalkInPOSContactToggleFavView(APIView):
    permission_classes = [IsAuthenticated]

    def patch(self, request, pk):
        if request.user.role not in ["manager", "preparing_staff", "super_admin"]:
            return Response({"error": "Permission denied"}, status=status.HTTP_403_FORBIDDEN)

        user = User.objects.filter(id=pk, role="customer").first()
        if not user:
            return Response({"error": "Contact not found"}, status=status.HTTP_404_NOT_FOUND)

        profile, _ = CustomerProfile.objects.get_or_create(
            user=user,
            defaults={"trust_score": 100, "total_orders": 0, "customer_code": _gen_customer_code()},
        )
        profile.is_favorite = not profile.is_favorite
        if not profile.customer_code:
            profile.customer_code = _gen_customer_code()
        profile.save(update_fields=["is_favorite", "customer_code"])

        return Response({
            "success": True,
            "contact": _serialize_contact(user, profile),
        })


class WalkInPOSHistoryView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        if request.user.role not in ["manager", "preparing_staff", "super_admin"]:
            return Response({"error": "Permission denied"}, status=status.HTTP_403_FORBIDDEN)

        shop = _get_pos_shop(request)
        if not shop:
            return Response({"error": "Shop not assigned"}, status=status.HTTP_400_BAD_REQUEST)

        tab = (request.GET.get("tab") or "COMPLETED").upper()
        q = (request.GET.get("q") or "").strip().lstrip("#")

        qs = Order.objects.filter(shop=shop, order_type="walkin").prefetch_related("items", "items__variant", "items__menu_item")

        if tab == "HELD":
            qs = qs.filter(is_held=True).exclude(status="cancelled")
        else:
            qs = qs.filter(Q(is_held=False) | Q(status="cancelled"))

        if q:
            digits = re.sub(r"\D", "", q)
            cond = (
                Q(token_number__icontains=q)
                | Q(order_number__icontains=q)
                | Q(customer_name__icontains=q)
                | Q(customer_phone__icontains=q)
            )
            if digits:
                cond |= Q(token_number__icontains=digits) | Q(customer_phone__icontains=digits)
            qs = qs.filter(cond)
        else:
            # Show recent 14 days for completed, all active held KOTs
            if tab != "HELD":
                since = timezone.now() - timedelta(days=14)
                qs = qs.filter(ordered_at__gte=since)

        qs = qs.order_by("-ordered_at")[:100]
        orders = [_serialize_pos_order(o) for o in qs]

        return Response({
            "orders": orders,
            "next_token": _peek_next_token(shop),
        })


class WalkInPOSPlaceView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        if request.user.role not in ["manager", "preparing_staff", "super_admin"]:
            return Response({"error": "Permission denied"}, status=status.HTTP_403_FORBIDDEN)

        shop = _get_pos_shop(request)
        if not shop:
            return Response({"error": "Shop not assigned"}, status=status.HTTP_400_BAD_REQUEST)

        data = request.data
        items_data = data.get("items") or []
        if not isinstance(items_data, list) or len(items_data) == 0:
            return Response({"error": "Add at least 1 item to bill"}, status=status.HTTP_400_BAD_REQUEST)

        order_id = data.get("order_id")
        status_kind = str(data.get("status_kind") or "COMPLETED").upper()
        is_held = status_kind == "HELD"

        order_type_pos = str(data.get("order_type") or "WALK_IN").upper()
        order_taking_method = "call" if order_type_pos == "CALL" else "walkin"

        timing = str(data.get("timing") or "NOW").upper()
        prep_time_raw = str(data.get("prep_time") or "").strip()
        if timing == "LATER":
            if not prep_time_raw:
                return Response({"error": "Select Prep / Pickup Time first"}, status=status.HTTP_400_BAD_REQUEST)
            pickup_type = "scheduled"
            prep_time = prep_time_raw
        else:
            pickup_type = "instant"
            prep_time = "NOW"

        pay_mode_raw = str(data.get("pay_mode") or "CASH").upper()
        pay_mode_map = {
            "CASH": "cash",
            "UPI": "upi",
            "CREDIT": "credit",
            "PARTS": "parts",
            "PENDING": "pending",
        }
        payment_method = pay_mode_map.get(pay_mode_raw, "cash")

        raw_parts = data.get("parts") or {}
        parts = {
            "cash": float(max(Decimal("0"), _to_decimal(raw_parts.get("cash")))),
            "upi": float(max(Decimal("0"), _to_decimal(raw_parts.get("upi")))),
            "credit": float(max(Decimal("0"), _to_decimal(raw_parts.get("credit")))),
            "pending": float(max(Decimal("0"), _to_decimal(raw_parts.get("pending")))),
        }

        cust_data = data.get("customer") or {}
        cust_name = str(cust_data.get("name") or "").strip()
        cust_phone_clean = _clean_phone_10(cust_data.get("phone") or "")
        has_customer = bool(cust_name and len(cust_phone_clean) == 10)

        is_cust_mandatory = (
            order_taking_method == "call"
            or timing == "LATER"
            or payment_method in ("credit", "pending")
            or (payment_method == "parts" and (parts["credit"] > 0 or parts["pending"] > 0))
        )
        if is_cust_mandatory and not has_customer:
            return Response(
                {"error": "Customer details are required for this order."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Compute line items & subtotal
        subtotal = Decimal("0.00")
        original_subtotal = Decimal("0.00")
        prepared_lines = []
        for raw_line in items_data:
            qty = int(raw_line.get("qty") or 0)
            if qty <= 0:
                continue
            price = max(Decimal("0.00"), _to_decimal(raw_line.get("price")))
            orig_price = max(Decimal("0.00"), _to_decimal(raw_line.get("origPrice", price)))
            name = str(raw_line.get("name") or "Item").strip()
            var_label = str(raw_line.get("variantLabel") or "").strip()
            display_name = f"{name} ({var_label})" if var_label else name
            note = str(raw_line.get("note") or "").strip()

            menu_item_obj = None
            raw_item_id = raw_line.get("itemId")
            if raw_item_id and str(raw_item_id).isdigit():
                menu_item_obj = MenuItem.objects.filter(id=int(raw_item_id)).first()

            variant_obj = None
            raw_var_id = raw_line.get("variantId")
            if raw_var_id and str(raw_var_id).isdigit():
                variant_obj = MenuItemVariant.objects.filter(id=int(raw_var_id)).first()

            line_total = (price * qty).quantize(Decimal("0.01"))
            line_orig_total = (orig_price * qty).quantize(Decimal("0.01"))
            subtotal += line_total
            original_subtotal += line_orig_total

            prepared_lines.append({
                "menu_item": menu_item_obj,
                "variant": variant_obj,
                "item_name": display_name,
                "original_price": line_orig_total,
                "final_price": line_total,
                "quantity": qty,
                "total_price": line_total,
                "note": note,
                "custom_rate": price if price != orig_price else None,
            })

        if not prepared_lines:
            return Response({"error": "Add at least 1 valid item to bill"}, status=status.HTTP_400_BAD_REQUEST)

        # Discount handling
        disc_in = data.get("discount") or {}
        disc_type = str(disc_in.get("type") or "none").lower()
        disc_val = max(Decimal("0"), _to_decimal(disc_in.get("value")))
        coupon_code = str(disc_in.get("code") or "").strip().upper()
        discount_amount = Decimal("0.00")
        coupon_obj = None
        discount_name = None
        promotion_type = "none"

        if disc_type == "coupon" and coupon_code:
            now = timezone.now()
            coupon_obj = Coupon.objects.filter(
                shop=shop,
                code__iexact=coupon_code,
                status="active",
                start_date__lte=now,
                end_date__gte=now,
            ).first()
            if not coupon_obj:
                return Response({"error": f"Invalid or expired coupon code: {coupon_code}"}, status=status.HTTP_400_BAD_REQUEST)
            if coupon_obj.minimum_order_amount and subtotal < coupon_obj.minimum_order_amount:
                return Response(
                    {"error": f"Minimum order ₹{coupon_obj.minimum_order_amount} required for {coupon_code}"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if coupon_obj.discount_type == "percentage":
                disc_val = coupon_obj.value
                discount_amount = (subtotal * min(Decimal("100"), disc_val) / Decimal("100")).quantize(Decimal("1"))
            else:
                disc_val = coupon_obj.value
                discount_amount = min(subtotal, disc_val).quantize(Decimal("1"))
            if coupon_obj.maximum_discount_amount is not None:
                discount_amount = min(discount_amount, coupon_obj.maximum_discount_amount)
            discount_name = coupon_obj.name or coupon_code
            promotion_type = "coupon"
        elif disc_type == "percent" and disc_val > 0:
            pct = min(Decimal("100"), disc_val)
            discount_amount = (subtotal * pct / Decimal("100")).quantize(Decimal("1"))
            disc_val = pct
            discount_name = f"{int(pct) if pct == int(pct) else pct}% Discount"
            promotion_type = "discount"
        elif disc_type == "flat" and disc_val > 0:
            discount_amount = min(subtotal, disc_val).quantize(Decimal("1"))
            disc_val = discount_amount
            discount_name = f"Flat ₹{int(discount_amount)} Off"
            promotion_type = "discount"
        else:
            disc_type = "none"
            disc_val = Decimal("0")
            coupon_code = ""

        final_total = max(Decimal("0.00"), subtotal - discount_amount)

        # Validate Parts sum
        if payment_method == "parts":
            sum_parts = round(parts["cash"] + parts["upi"] + parts["credit"] + parts["pending"], 2)
            target_total = round(float(final_total), 2)
            if abs(sum_parts - target_total) > 0.01:
                return Response(
                    {"error": f"Parts payment total (₹{sum_parts}) must equal bill total (₹{target_total})"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        else:
            parts = {
                "cash": float(final_total) if payment_method == "cash" else 0,
                "upi": float(final_total) if payment_method == "upi" else 0,
                "credit": float(final_total) if payment_method == "credit" else 0,
                "pending": float(final_total) if payment_method == "pending" else 0,
            }

        # Payment status
        if is_held:
            payment_status = "unpaid"
            paid_at = None
        elif payment_method in ("credit", "pending"):
            payment_status = "unpaid"
            paid_at = None
        elif payment_method == "parts" and (parts["credit"] > 0 or parts["pending"] > 0):
            payment_status = "unpaid"
            paid_at = None
        else:
            payment_status = "paid"
            paid_at = timezone.now()

        # Customer linkage
        customer_obj = None
        created_customer = False
        if has_customer:
            from orders.views import get_or_create_customer
            customer_obj, created_customer = get_or_create_customer(cust_phone_clean, cust_name)
            if customer_obj:
                prof, _ = CustomerProfile.objects.get_or_create(
                    user=customer_obj,
                    defaults={"trust_score": 100, "total_orders": 0, "customer_code": _gen_customer_code()},
                )
                if not prof.customer_code:
                    prof.customer_code = _gen_customer_code()
                    prof.save(update_fields=["customer_code"])

        common_note = str(data.get("common_note") or "").strip()

        # Create or Update Order
        is_edit = False
        if order_id and str(order_id).isdigit():
            order = Order.objects.select_for_update().filter(
                id=int(order_id),
                shop=shop,
                order_type="walkin",
            ).first()
            if not order:
                return Response({"error": "Order not found"}, status=status.HTTP_404_NOT_FOUND)
            if order.status == "cancelled":
                return Response({"error": "Cancelled order cannot be edited"}, status=status.HTTP_400_BAD_REQUEST)
            is_edit = True
        else:
            order = Order(
                order_number=generate_walkin_order_number(shop),
                shop=shop,
                order_type="walkin",
                status="accepted",
                accepted_at=timezone.now(),
            )

        order.customer = customer_obj
        order.customer_name = (customer_obj.first_name if customer_obj else cust_name) or "Walk-In Customer"
        order.customer_phone = (customer_obj.phone if customer_obj else (f"+91{cust_phone_clean}" if cust_phone_clean else ""))
        order.order_taking_method = order_taking_method
        order.pickup_type = pickup_type
        order.prep_time = prep_time
        order.payment_method = payment_method
        order.payment_status = payment_status
        order.payment_parts = parts
        if paid_at:
            order.paid_at = order.paid_at or paid_at
        elif payment_status == "unpaid":
            order.paid_at = None

        order.notes = common_note
        order.original_amount = subtotal
        order.discount_amount = discount_amount
        order.total_amount = final_total
        order.discount_type = disc_type
        order.discount_value = disc_val
        order.coupon_code = coupon_code
        order.coupon = coupon_obj
        order.discount_name = discount_name
        order.promotion_type = promotion_type
        order.is_held = is_held

        if not is_edit:
            order.save()
            assign_walkin_token(order)
            if customer_obj:
                prof, _ = CustomerProfile.objects.get_or_create(user=customer_obj)
                prof.total_orders += 1
                prof.save(update_fields=["total_orders"])
        else:
            order.save()
            order.items.all().delete()

        # Create OrderItems
        for line in prepared_lines:
            OrderItem.objects.create(
                order=order,
                menu_item=line["menu_item"],
                variant=line["variant"],
                item_name=line["item_name"],
                original_price=line["original_price"],
                discount_amount=Decimal("0.00"),
                final_price=line["final_price"],
                quantity=line["quantity"],
                total_price=line["total_price"],
                promotion_type="none",
                note=line["note"],
                custom_rate=line["custom_rate"],
            )

        if created_customer and customer_obj and customer_obj.phone:
            try:
                WhatsAppService.send_welcome(
                    phone=customer_obj.phone,
                    customer_name=customer_obj.first_name or "Customer",
                )
            except Exception as exc:
                logger.warning(f"POS welcome WhatsApp failed: {exc}")

        try:
            send_order_update(order)
        except Exception as exc:
            logger.warning(f"WebSocket order update failed: {exc}")

        order.refresh_from_db()
        return Response({
            "success": True,
            "message": "Order updated successfully" if is_edit else ("KOT held successfully" if is_held else "Bill saved successfully"),
            "order": _serialize_pos_order(order),
            "next_token": _peek_next_token(shop),
        }, status=status.HTTP_200_OK if is_edit else status.HTTP_201_CREATED)


class WalkInPOSCancelView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        if request.user.role not in ["manager", "super_admin"]:
            return Response({"error": "Only managers can cancel walk-in orders."}, status=status.HTTP_403_FORBIDDEN)

        shop = _get_pos_shop(request)
        qs = Order.objects.filter(id=pk, order_type="walkin")
        if request.user.role != "super_admin" and shop:
            qs = qs.filter(shop=shop)
        order = qs.first()
        if not order:
            return Response({"error": "Walk-In order not found"}, status=status.HTTP_404_NOT_FOUND)

        if order.status == "cancelled":
            return Response({"error": "Order is already cancelled"}, status=status.HTTP_400_BAD_REQUEST)

        reason = str(request.data.get("reason") or "").strip()
        if not reason:
            return Response({"error": "Please select a cancellation reason"}, status=status.HTTP_400_BAD_REQUEST)

        order.status = "cancelled"
        order.is_held = False
        order.rejection_reason = reason
        order.save(update_fields=["status", "is_held", "rejection_reason"])

        try:
            send_order_update(order)
        except Exception as exc:
            logger.warning(f"WebSocket cancel update failed: {exc}")

        return Response({
            "success": True,
            "message": "Order cancelled",
            "order": _serialize_pos_order(order),
        })
