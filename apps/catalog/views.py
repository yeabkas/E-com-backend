import csv
import uuid
from decimal import Decimal as DDecimal
import django_filters
from django.core.cache import cache
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.text import slugify as _slugify
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework import generics, permissions, filters, viewsets, status
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError as DRFValidationError
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import Category, CategoryChangeRequest, Product, Inventory, ProductImage
from .serializers import (
    CategorySerializer, CategoryChangeRequestSerializer,
    ProductListSerializer, ProductDetailSerializer,
    ProductAdminSerializer, InventoryAdminSerializer, ProductImageSerializer,
    RestockSubscriptionSerializer, SellerInfoSerializer,
    build_category_tree_context, validate_category_parent, validate_unique_category_name,
)
from .signals import revalidate_frontend
from apps.users.models import User
from apps.users.permissions import IsStoreAdmin


def _invalidate_category_caches():
    cache.delete('catalog:categories:v1')
    revalidate_frontend(['categories', 'products'])


def _extract_category_image_update(request):
    """
    Inspect request for uploaded image file or image_data string.
    Returns (provided: bool, data_uri_or_none: str | None).
    """
    upload = request.FILES.get('image') if hasattr(request, 'FILES') else None
    has_data_key = 'image_data' in request.data
    raw_data = request.data.get('image_data') if has_data_key else None

    if not upload and not has_data_key:
        return False, None

    if not upload and (raw_data is None or str(raw_data).strip() == ''):
        return True, None

    from apps.users.views import process_avatar_to_data_uri
    source = upload or raw_data
    data_uri = process_avatar_to_data_uri(source, max_dim=400, quality=85)
    return True, data_uri


def _parse_bool(val):
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        cleaned = val.strip().lower()
        if cleaned in ('true', '1', 'yes', 'on'):
            return True
        if cleaned in ('false', '0', 'no', 'off'):
            return False
    return bool(val)


def _extract_validation_message(exc, preferred_key=None):
    detail = getattr(exc, 'message_dict', None) or getattr(exc, 'detail', exc)
    if isinstance(detail, dict):
        if preferred_key and preferred_key in detail:
            val = detail[preferred_key]
        else:
            val = next(iter(detail.values()), 'Validation failed.')
        return str(val[0] if isinstance(val, list) else val)
    if isinstance(detail, list):
        return str(detail[0])
    return str(detail)


def _validate_unique_name_or_error(name, parent, exclude_id=None):
    try:
        validate_unique_category_name(name, parent, exclude_id=exclude_id)
    except DRFValidationError as exc:
        return Response({'error': _extract_validation_message(exc, 'name')}, status=status.HTTP_400_BAD_REQUEST)
    return None


def _resolve_parent_or_error(parent_id, instance=None, user=None):
    """Look up parent UUID and run cycle/status/ownership/max-depth validation."""
    if parent_id in (None, ''):
        return None, None
    try:
        parent = Category.objects.select_related('parent').get(id=parent_id)
    except (Category.DoesNotExist, ValueError, TypeError):
        return None, Response({'error': 'Parent category not found.'}, status=status.HTTP_400_BAD_REQUEST)
    try:
        validate_category_parent(instance, parent, user=user)
    except DRFValidationError as exc:
        return None, Response({'error': _extract_validation_message(exc, 'parent')}, status=status.HTTP_400_BAD_REQUEST)
    return parent, None


def _create_category_respecting_role(request):
    """Shared category creation logic enforcing seller approval and validation."""
    name = (request.data.get('name') or '').strip()
    if not name:
        return Response({'error': 'Category name is required.'}, status=status.HTTP_400_BAD_REQUEST)

    user = request.user
    is_admin = getattr(user, 'role', None) == 'ADMIN'
    parent, err_resp = _resolve_parent_or_error(request.data.get('parent'), user=user)
    if err_resp is not None:
        return err_resp

    description = (request.data.get('description') or '').strip()
    icon = (request.data.get('icon') or '').strip()[:50]

    try:
        img_provided, img_data = _extract_category_image_update(request)
    except Exception:
        return Response({'error': 'Invalid category image format.'}, status=status.HTTP_400_BAD_REQUEST)

    try:
        display_order = max(0, int(request.data.get('display_order', 0) or 0)) if is_admin else 0
    except (TypeError, ValueError):
        display_order = 0
    is_featured = _parse_bool(request.data.get('is_featured', False)) if is_admin else False

    slug_override = ''
    if is_admin and request.data.get('slug'):
        slug_override = _slugify(str(request.data.get('slug')))
        if slug_override and Category.objects.filter(slug=slug_override).exists():
            return Response({'error': 'A category with this slug already exists.'}, status=status.HTTP_400_BAD_REQUEST)

    existing = Category.objects.filter(name__iexact=name, parent=parent).first()
    if existing:
        # Rejected owner category can be cleanly resubmitted
        if existing.approval_status == 'REJECTED' and (is_admin or existing.owner_id == user.id):
            existing.approval_status = 'APPROVED' if is_admin else 'PENDING'
            existing.rejection_reason = ''
            existing.is_active = True
            if 'description' in request.data:
                existing.description = description
            if 'icon' in request.data:
                existing.icon = icon
            if img_provided:
                existing.image_data = img_data
            existing.save()
            if is_admin:
                _invalidate_category_caches()
                return Response(CategorySerializer(existing).data, status=status.HTTP_200_OK)
            return Response(
                {
                    **CategorySerializer(existing).data,
                    'message': 'Category resubmitted for admin approval.',
                },
                status=status.HTTP_200_OK,
            )

        if not existing.is_active:
            if not is_admin:
                return Response(
                    {'error': 'A disabled category with this name already exists at this level. Contact an administrator.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            existing.is_active = True
            existing.approval_status = 'APPROVED'
            existing.rejection_reason = ''
            existing.save()
            _invalidate_category_caches()
            return Response(CategorySerializer(existing).data, status=status.HTTP_200_OK)

        scope_label = f'under "{parent.name}"' if parent else 'at the top level'
        if existing.approval_status == 'APPROVED':
            return Response(
                {'error': f'An approved category named "{existing.name}" already exists {scope_label}.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if existing.approval_status == 'PENDING':
            msg = (
                f'You already submitted "{existing.name}" {scope_label} and it is awaiting admin approval.'
                if existing.owner_id == user.id
                else f'A pending category named "{existing.name}" is already under review {scope_label}.'
            )
            return Response({'error': msg}, status=status.HTTP_400_BAD_REQUEST)
        return Response(
            {'error': f'A category named "{existing.name}" already exists {scope_label}. Choose a different name.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    category = Category(
        name=name,
        slug=slug_override,
        parent=parent,
        owner=None if is_admin else user,
        approval_status='APPROVED' if is_admin else 'PENDING',
        description=description,
        icon=icon,
        image_data=img_data if img_provided else None,
        display_order=display_order,
        is_featured=is_featured,
    )
    category.save()

    if is_admin:
        _invalidate_category_caches()
        return Response(CategorySerializer(category).data, status=status.HTTP_201_CREATED)

    return Response(
        {
            **CategorySerializer(category).data,
            'message': 'Category submitted for admin approval.',
        },
        status=status.HTTP_201_CREATED,
    )


class CategoryListView(generics.ListCreateAPIView):
    """
    GET /api/v1/catalog/categories/
    List active, approved root categories with nested approved subcategories & recursive product counts.
    POST /api/v1/catalog/categories/
    Create a category (Admins apply immediately; Sellers create PENDING category).
    """
    serializer_class = CategorySerializer
    permission_classes = [permissions.AllowAny]
    pagination_class = None

    def get_queryset(self):
        return Category.objects.filter(parent__isnull=True, is_active=True, approval_status='APPROVED')

    def list(self, request, *args, **kwargs):
        cache_key = 'catalog:categories:v1'
        data = cache.get(cache_key)
        if data is None:
            ctx = build_category_tree_context(only_approved_and_active=True)
            roots = ctx['cat_children_map'].get(None, [])
            data = list(CategorySerializer(roots, many=True, context=ctx).data)
            cache.set(cache_key, data, timeout=300)
        return Response(data)

    def create(self, request, *args, **kwargs):
        user = getattr(request, 'user', None)
        if not user or not user.is_authenticated or getattr(user, 'role', None) not in ('ADMIN', 'SELLER'):
            return Response({'error': 'Authentication as Admin or Seller required.'}, status=status.HTTP_403_FORBIDDEN)
        return _create_category_respecting_role(request)


class CategoryDetailView(generics.RetrieveAPIView):
    """
    GET /api/v1/catalog/categories/{slug}/
    Retrieve a single active, approved category with ancestors, subcategories, and cumulative product count.
    """
    serializer_class = CategorySerializer
    permission_classes = [permissions.AllowAny]
    lookup_field = 'slug'

    def get_queryset(self):
        return Category.objects.filter(is_active=True, approval_status='APPROVED')

    def retrieve(self, request, *args, **kwargs):
        instance = self.get_object()
        ctx = build_category_tree_context(only_approved_and_active=True)
        serializer = self.get_serializer(instance, context={'request': request, **ctx})
        return Response(serializer.data)


class ProductFilter(django_filters.FilterSet):
    min_price = django_filters.NumberFilter(field_name="base_price", lookup_expr='gte')
    max_price = django_filters.NumberFilter(field_name="base_price", lookup_expr='lte')
    category = django_filters.CharFilter(method='filter_category')
    seller = django_filters.UUIDFilter(field_name="seller__id")

    class Meta:
        model = Product
        fields = ['category', 'min_price', 'max_price', 'seller']

    def filter_category(self, queryset, name, value):
        if not value:
            return queryset
        val_str = str(value).strip()
        cat = Category.objects.filter(slug=val_str).first()
        if not cat:
            try:
                cat = Category.objects.filter(id=uuid.UUID(val_str)).first()
            except (ValueError, AttributeError):
                pass

        if not cat:
            return queryset.filter(Q(category__slug=val_str) | Q(category__name__iexact=val_str))

        # Collect this category and all active descendant subcategories safely (cycle-proof)
        category_ids = {cat.id}
        frontier = [cat.id]
        while frontier:
            child_ids = list(
                Category.objects.filter(parent_id__in=frontier, is_active=True).values_list('id', flat=True)
            )
            next_frontier = [cid for cid in child_ids if cid not in category_ids]
            if not next_frontier:
                break
            category_ids.update(next_frontier)
            frontier = next_frontier

        return queryset.filter(category_id__in=category_ids)


class ProductListView(generics.ListAPIView):
    """
    GET /api/v1/catalog/products/
    List active products with filtering, searching, and ordering.
    """
    serializer_class = ProductListSerializer
    permission_classes = [permissions.AllowAny]
    filter_backends = [DjangoFilterBackend, filters.OrderingFilter]
    filterset_class = ProductFilter

    def get_queryset(self):
        # Only return active products, prefetch related to optimize queries
        qs = Product.objects.filter(is_active=True).select_related('category', 'seller').prefetch_related('images')

        seller_id = self.request.query_params.get('seller') or self.request.query_params.get('seller_id')
        if seller_id:
            qs = qs.filter(seller_id=seller_id)

        search = self.request.query_params.get('search')
        if search:
            from django.db import connection
            if connection.vendor == 'postgresql':
                # The generated tsvector column and GIN index are created in migration 0009.
                # Include category-name matches for parity with the SQLite fallback.
                qs = qs.extra(
                    select={
                        'rank': "ts_rank(search_vector, plainto_tsquery('simple', %s))",
                    },
                    select_params=[search],
                    where=[
                        "(search_vector @@ plainto_tsquery('simple', %s) "
                        "OR category_id IN (SELECT id FROM categories WHERE name ILIKE %s))"
                    ],
                    params=[search, f'%{search}%'],
                    order_by=['-rank'],
                )
                return qs
            return qs.filter(
                Q(name__icontains=search)
                | Q(description__icontains=search)
                | Q(category__name__icontains=search)
            )

        ranked_only = self.request.query_params.get('ranked_only')
        if ranked_only:
            return qs.filter(ranking__gt=0).order_by('ranking', '-created_at')

        landing = self.request.query_params.get('landing')
        if landing:
            from django.db.models import Case, When, Value, IntegerField
            return qs.annotate(
                has_rank=Case(
                    When(ranking__gt=0, then=Value(0)),
                    default=Value(1),
                    output_field=IntegerField()
                )
            ).order_by('has_rank', 'ranking', '-created_at')

        return qs

    search_fields = ['name', 'description']
    ordering_fields = ['base_price', 'created_at', 'average_rating', 'ranking', 'sales_count']


class SellerListView(generics.ListAPIView):
    """
    GET /api/v1/catalog/sellers/
    List active shops/sellers with product count, profile picture, etc.
    """
    serializer_class = SellerInfoSerializer
    permission_classes = [permissions.AllowAny]
    pagination_class = None

    def get_queryset(self):
        qs = User.objects.filter(
            Q(role='SELLER') | Q(products__isnull=False),
            is_active=True,
            is_suspended=False
        ).distinct()

        search = self.request.query_params.get('search')
        if search:
            qs = qs.filter(
                Q(first_name__icontains=search) |
                Q(last_name__icontains=search) |
                Q(email__icontains=search)
            )

        return qs.order_by('-created_at')


class SellerDetailView(generics.RetrieveAPIView):
    """
    GET /api/v1/catalog/sellers/<pk>/
    Get public seller/shop profile by user ID.
    """
    serializer_class = SellerInfoSerializer
    permission_classes = [permissions.AllowAny]
    lookup_field = 'pk'

    def get_queryset(self):
        return User.objects.filter(is_active=True, is_suspended=False)


class ProductDetailView(generics.RetrieveAPIView):
    """
    GET /api/v1/catalog/products/{slug}/
    Get product details by slug.
    """
    serializer_class = ProductDetailSerializer
    permission_classes = [permissions.AllowAny]
    lookup_field = 'slug'

    def get_queryset(self):
        # Include inactive products if user is admin, else only active
        user = self.request.user
        qs = Product.objects.select_related(
            'category', 'category__parent', 'category__parent__parent', 'seller'
        ).prefetch_related('images', 'variants')
        if user.is_authenticated and (
            getattr(user, 'is_staff', False) or getattr(user, 'role', None) == 'ADMIN'
        ):
            return qs
        return qs.filter(is_active=True)


class RestockSubscriptionCreateView(generics.CreateAPIView):
    serializer_class = RestockSubscriptionSerializer
    permission_classes = [AllowAny]

    def perform_create(self, serializer):
        user = self.request.user if getattr(self.request, 'user', None) and self.request.user.is_authenticated else None
        serializer.save(user=user)


def _resolve_csv_category_path(cat_path_str, user):
    """
    Resolve or create a hierarchical category path (e.g. 'Apparel > Men > Shoes').
    Admins create missing segments as APPROVED; sellers create them as PENDING owned by the seller.
    Returns (category_instance, pending_created_count).
    """
    is_admin = getattr(user, 'role', None) == 'ADMIN'
    raw = (cat_path_str or '').strip()

    if not raw:
        default_cat = Category.objects.filter(is_active=True, approval_status='APPROVED').first()
        if default_cat is None:
            default_cat = Category.objects.filter(is_active=True).first()
        if default_cat is None:
            default_cat = Category.objects.create(
                name='General',
                owner=None if is_admin else user,
                approval_status='APPROVED' if is_admin else 'PENDING',
            )
            return default_cat, (0 if is_admin else 1)
        return default_cat, 0

    segments = [seg.strip() for seg in raw.split('>') if seg.strip()]
    if len(segments) > Category.MAX_DEPTH:
        raise ValueError(f'Category path "{raw}" exceeds maximum nesting depth of {Category.MAX_DEPTH}.')

    # Single-segment backward compatibility: match root first, then any existing active category by name
    if len(segments) == 1:
        seg = segments[0]
        existing = (
            Category.objects.filter(parent__isnull=True, name__iexact=seg).first()
            or Category.objects.filter(name__iexact=seg, is_active=True).order_by('parent_id').first()
        )
        if existing:
            if not existing.is_active:
                if not is_admin:
                    raise ValueError(f'Category "{seg}" is currently inactive.')
                existing.is_active = True
                existing.save(update_fields=['is_active', 'updated_at'])
            if existing.approval_status == 'REJECTED':
                raise ValueError(f'Category "{seg}" was rejected and cannot be used.')
            return existing, 0

        cat = Category.objects.create(
            name=seg,
            parent=None,
            owner=None if is_admin else user,
            approval_status='APPROVED' if is_admin else 'PENDING',
        )
        return cat, (0 if is_admin else 1)

    parent = None
    pending_created = 0
    for seg in segments:
        existing = Category.objects.filter(parent=parent, name__iexact=seg).first()
        if existing:
            if not existing.is_active:
                if not is_admin:
                    raise ValueError(f'Category "{seg}" is currently inactive.')
                existing.is_active = True
                existing.save(update_fields=['is_active', 'updated_at'])
            if existing.approval_status == 'REJECTED':
                raise ValueError(f'Category "{seg}" was rejected and cannot be used.')
            if not is_admin and existing.approval_status == 'PENDING' and existing.owner_id != user.id:
                raise ValueError(f'Category "{seg}" is pending approval under another seller.')
            parent = existing
        else:
            parent = Category.objects.create(
                name=seg,
                parent=parent,
                owner=None if is_admin else user,
                approval_status='APPROVED' if is_admin else 'PENDING',
            )
            if not is_admin:
                pending_created += 1

    return parent, pending_created


class AdminProductImportView(APIView):
    permission_classes = [AllowAny]

    def _auth_ok(self, request):
        user = getattr(request, 'user', None)
        if not user or not user.is_authenticated:
            return False
        if getattr(user, 'role', None) not in ('ADMIN', 'SELLER'):
            return False
        return True

    def post(self, request):
        if not self._auth_ok(request):
            return Response({'error': 'Forbidden'}, status=status.HTTP_403_FORBIDDEN)
        upload = request.FILES.get('file')
        if not upload:
            return Response({'error': 'file is required'}, status=status.HTTP_400_BAD_REQUEST)
        if upload.size > 5 * 1024 * 1024:
            return Response({'error': 'CSV file must be 5 MB or smaller.'}, status=status.HTTP_400_BAD_REQUEST)
        text = upload.read().decode('utf-8', errors='replace')
        reader = csv.DictReader(text.splitlines())
        seller = request.user if getattr(request.user, 'role', None) == 'SELLER' else None
        created = 0
        inventory_created = 0
        inventory_updated = 0
        categories_created_pending = 0
        errors = []
        for idx, row in enumerate(reader, start=2):
            row_created = 0
            row_inventory_created = 0
            row_inventory_updated = 0
            row_cat_pending = 0
            try:
                with transaction.atomic():
                    product_slug = (row.get('product_slug') or row.get('slug') or '').strip()
                    sku = (row.get('sku') or '').strip()
                    quantity_raw = row.get('quantity')
                    if quantity_raw in (None, ''):
                        quantity_raw = row.get('stock')
                    if product_slug and quantity_raw in (None, ''):
                        raise ValueError('quantity is required when product_slug is provided')
                    quantity = int(quantity_raw or 0)
                    if quantity < 0:
                        raise ValueError('quantity cannot be negative')
                    threshold_raw = row.get('low_stock_threshold')
                    threshold = int(threshold_raw) if threshold_raw not in (None, '') else None
                    if threshold is not None and threshold < 0:
                        raise ValueError('low_stock_threshold cannot be negative')
                    variant = (row.get('variant') or row.get('variant_label') or 'Default').strip()

                    product = None
                    if product_slug:
                        # Inventory-only rows update an existing product's variant.
                        product_qs = Product.objects.filter(slug=product_slug)
                        if seller is not None:
                            product_qs = product_qs.filter(seller=seller)
                        product = product_qs.first()
                        if product is None:
                            raise ValueError(f'product_slug "{product_slug}" not found')
                        if not sku:
                            raise ValueError('sku is required when product_slug is provided')
                    else:
                        name = (row.get('name') or '').strip()
                        if not name:
                            raise ValueError('missing name or product_slug')
                        cat, row_cat_pending = _resolve_csv_category_path(row.get('category'), request.user)
                        price_raw = row.get('price') or row.get('base_price') or '0'
                        base_price = DDecimal(price_raw)
                        is_active_str = (row.get('is_active') or 'true').strip().lower()
                        product = Product.objects.create(
                            name=name,
                            description=(row.get('description') or '').strip(),
                            base_price=base_price,
                            category=cat,
                            is_active=is_active_str in ('1', 'true', 'yes'),
                            seller=seller,
                        )
                        row_created += 1

                    if sku:
                        inventory, inv_created = Inventory.objects.get_or_create(
                            sku=sku,
                            defaults={
                                'product': product,
                                'variant_label': variant or 'Default',
                                'quantity_available': quantity,
                                'low_stock_threshold': threshold if threshold is not None else 5,
                            },
                        )
                        if not inv_created and inventory.product_id != product.id:
                            raise ValueError(f'sku "{sku}" belongs to another product')
                        if not inv_created:
                            inventory.quantity_available = quantity
                            inventory.variant_label = variant or inventory.variant_label
                            if threshold is not None:
                                inventory.low_stock_threshold = threshold
                            inventory.save()
                            row_inventory_updated += 1
                        else:
                            row_inventory_created += 1
                created += row_created
                inventory_created += row_inventory_created
                inventory_updated += row_inventory_updated
                categories_created_pending += row_cat_pending
            except Exception as e:
                errors.append({'row': idx, 'error': str(e)})
        return Response({
            'created': created,
            'inventory_created': inventory_created,
            'inventory_updated': inventory_updated,
            'categories_created_pending': categories_created_pending,
            'errors': errors,
        })


class IsAdminOrSeller(permissions.BasePermission):
    def has_permission(self, request, view):
        user = request.user
        return bool(
            user
            and user.is_authenticated
            and (
                getattr(user, 'role', None) in ('ADMIN', 'SELLER')
                or getattr(user, 'is_staff', False)
            )
        )


class AdminProductViewSet(viewsets.ModelViewSet):
    """Admin API for Products. Admins see all; sellers see and manage only their own."""
    serializer_class = ProductAdminSerializer
    permission_classes = [IsAdminOrSeller]

    def _auth_ok(self, request):
        user = getattr(request, 'user', None)
        if not user or not user.is_authenticated:
            return False
        if getattr(user, 'role', None) not in ('ADMIN', 'SELLER'):
            return False
        return True
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['name', 'slug']
    ordering_fields = ['created_at', 'ranking', 'base_price', 'name']

    @action(detail=False, methods=['post'], url_path='set-ranking')
    def set_ranking(self, request):
        if not self._auth_ok(request):
            return Response({'error': 'Forbidden'}, status=status.HTTP_403_FORBIDDEN)
        if getattr(request.user, 'role', None) != 'ADMIN':
            return Response({'error': 'Only administrators can configure landing page ranking.'}, status=status.HTTP_403_FORBIDDEN)

        rankings = request.data.get('rankings')
        if isinstance(rankings, list):
            for item in rankings:
                pid = item.get('id')
                rank = item.get('ranking', 0)
                if pid:
                    Product.objects.filter(id=pid).update(ranking=max(0, int(rank)))
            return Response({'status': 'Rankings updated successfully.'}, status=status.HTTP_200_OK)

        product_id = request.data.get('product_id')
        if product_id:
            rank = int(request.data.get('ranking', 0))
            Product.objects.filter(id=product_id).update(ranking=max(0, rank))
            return Response({'status': 'Ranking updated successfully.'}, status=status.HTTP_200_OK)

        return Response({'error': 'Invalid payload.'}, status=status.HTTP_400_BAD_REQUEST)

    def get_queryset(self):
        qs = Product.objects.all()
        if getattr(self.request.user, 'role', None) == 'SELLER':
            return qs.filter(seller=self.request.user)
        return qs

    def perform_create(self, serializer):
        if getattr(self.request.user, 'role', None) == 'SELLER':
            serializer.save(seller=self.request.user)
        else:
            serializer.save()

    def perform_update(self, serializer):
        if getattr(self.request.user, 'role', None) == 'SELLER':
            new_seller = serializer.validated_data.get('seller', serializer.instance.seller)
            if new_seller is None or new_seller.id != self.request.user.id:
                raise permissions.PermissionDenied('You cannot transfer product ownership.')
        serializer.save()

    @action(detail=True, methods=['post'], url_path='images')
    def upload_images(self, request, pk=None):
        """POST /catalog/admin/products/{id}/images/ — multipart 'images' files."""
        product = self.get_object()
        files = request.FILES.getlist('images')
        if not files:
            return Response({'error': "No files provided under the 'images' field."}, status=status.HTTP_400_BAD_REQUEST)

        import base64
        import io
        from PIL import Image

        created = []
        existing = product.images.count()
        for i, f in enumerate(files):
            # Process & optimize image with Pillow to create base64 data URI
            try:
                im = Image.open(f)
                im.thumbnail((1200, 1200), Image.Resampling.LANCZOS)
                out_fmt = 'PNG' if getattr(im, 'format', None) == 'PNG' else 'JPEG'
                if out_fmt == 'JPEG' and im.mode in ('RGBA', 'P', 'LA'):
                    im = im.convert('RGB')
                out_buf = io.BytesIO()
                im.save(out_buf, format=out_fmt, quality=85, optimize=True)
                b64_str = base64.b64encode(out_buf.getvalue()).decode('utf-8')
                mime = 'image/png' if out_fmt == 'PNG' else 'image/jpeg'
                data_uri = f"data:{mime};base64,{b64_str}"
            except Exception:
                f.seek(0)
                content = f.read()
                content_type = getattr(f, 'content_type', 'image/jpeg') or 'image/jpeg'
                b64_str = base64.b64encode(content).decode('utf-8')
                data_uri = f"data:{content_type};base64,{b64_str}"

            alt_text = request.data.get('alt_text', '') or product.name
            is_primary = (existing == 0 and i == 0)

            # Save with disk file if writable; gracefully fallback to database-only image_data on read-only environments
            try:
                f.seek(0)
                img = ProductImage.objects.create(
                    product=product,
                    image=f,
                    image_data=data_uri,
                    alt_text=alt_text,
                    is_primary=is_primary,
                    order=existing + i,
                )
            except Exception:
                img = ProductImage.objects.create(
                    product=product,
                    image=None,
                    image_data=data_uri,
                    alt_text=alt_text,
                    is_primary=is_primary,
                    order=existing + i,
                )
            created.append(img)
        return Response(ProductImageSerializer(created, many=True, context={'request': request}).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['delete'], url_path='images/(?P<image_id>[^/.]+)')
    def delete_image(self, request, pk=None, image_id=None):
        product = self.get_object()
        try:
            img = product.images.get(id=image_id)
        except ProductImage.DoesNotExist:
            return Response({'error': 'Image not found.'}, status=status.HTTP_404_NOT_FOUND)
        was_primary = img.is_primary
        img.delete()
        if was_primary:
            first = product.images.first()
            if first:
                first.is_primary = True
                first.save()
        return Response(status=status.HTTP_204_NO_CONTENT)

class AdminInventoryViewSet(viewsets.ModelViewSet):
    """Admin API for Inventory. Sellers see only inventory of their own products."""
    serializer_class = InventoryAdminSerializer
    permission_classes = [IsAdminOrSeller]

    def _auth_ok(self, request):
        user = getattr(request, 'user', None)
        if not user or not user.is_authenticated:
            return False
        if getattr(user, 'role', None) not in ('ADMIN', 'SELLER'):
            return False
        return True
    filter_backends = [DjangoFilterBackend, filters.SearchFilter]
    filterset_fields = ['product']
    search_fields = ['sku', 'variant_label']

    def get_queryset(self):
        qs = Inventory.objects.all()
        if getattr(self.request.user, 'role', None) == 'SELLER':
            return qs.filter(product__seller=self.request.user)
        return qs

    def perform_create(self, serializer):
        if getattr(self.request.user, 'role', None) == 'SELLER':
            product = serializer.validated_data.get('product')
            if product is None or product.seller_id != self.request.user.id:
                raise PermissionDenied('You can only add inventory to your own products.')
        serializer.save()

    def perform_update(self, serializer):
        if getattr(self.request.user, 'role', None) == 'SELLER':
            product = serializer.validated_data.get('product', serializer.instance.product)
            if product is None or product.seller_id != self.request.user.id:
                raise PermissionDenied('You can only update inventory for your own products.')
        serializer.save()


class AdminCategoryViewSet(viewsets.ModelViewSet):
    """
    CRUD API for Categories with approval workflow, hierarchy checks, reorder, and product reassignment.
    Admins: full immediate CRUD + reorder + reassign.
    Sellers: create goes to PENDING; edit/delete on PENDING/REJECTED updates draft directly;
             edit/delete on APPROVED creates CategoryChangeRequests.
    """
    serializer_class = CategorySerializer
    pagination_class = None
    permission_classes = [IsAdminOrSeller]
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['name', 'slug', 'description']
    ordering_fields = ['display_order', 'name', 'created_at']

    def _auth_ok(self, request):
        user = getattr(request, 'user', None)
        if not user or not user.is_authenticated:
            return False
        if getattr(user, 'role', None) not in ('ADMIN', 'SELLER'):
            return False
        return True

    def _serializer_context(self, request):
        ctx = build_category_tree_context(only_approved_and_active=False, user=request.user)
        return {'request': request, 'include_unapproved': True, 'scope_user': request.user, **ctx}

    def get_queryset(self):
        qs = Category.objects.select_related('parent', 'owner').order_by('display_order', 'name')
        user = self.request.user

        # Sellers see: all approved categories + their own pending/rejected ones
        if getattr(user, 'role', None) == 'SELLER':
            qs = qs.filter(Q(approval_status='APPROVED') | Q(owner=user))

        active_only = self.request.query_params.get('active_only')
        if active_only in ('1', 'true', 'yes'):
            qs = qs.filter(is_active=True)

        status_filter = self.request.query_params.get('approval_status')
        if status_filter:
            qs = qs.filter(approval_status=status_filter)

        return qs

    def list(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset())
        serializer = self.get_serializer(queryset, many=True, context=self._serializer_context(request))
        return Response(serializer.data)

    def retrieve(self, request, *args, **kwargs):
        instance = self.get_object()
        serializer = self.get_serializer(instance, context=self._serializer_context(request))
        return Response(serializer.data)

    def create(self, request, *args, **kwargs):
        if not self._auth_ok(request):
            return Response({'error': 'Forbidden'}, status=status.HTTP_403_FORBIDDEN)
        return _create_category_respecting_role(request)

    def update(self, request, *args, **kwargs):
        if not self._auth_ok(request):
            return Response({'error': 'Forbidden'}, status=status.HTTP_403_FORBIDDEN)

        user = request.user
        is_admin = getattr(user, 'role', None) == 'ADMIN'
        category = self.get_object()

        if is_admin:
            partial = kwargs.pop('partial', False)
            data = request.data.copy() if hasattr(request.data, 'copy') else dict(request.data)
            approve_ancestors = _parse_bool(data.pop('approve_ancestors', False))
            if isinstance(approve_ancestors, list):
                approve_ancestors = _parse_bool(approve_ancestors[0] if approve_ancestors else False)
            try:
                img_provided, img_data = _extract_category_image_update(request)
                if img_provided:
                    data['image_data'] = img_data
            except Exception:
                return Response({'error': 'Invalid category image format.'}, status=status.HTTP_400_BAD_REQUEST)

            prev_status = category.approval_status
            serializer = self.get_serializer(category, data=data, partial=partial)
            serializer.is_valid(raise_exception=True)
            next_status = serializer.validated_data.get('approval_status', prev_status)
            next_reason = (serializer.validated_data.get('rejection_reason', category.rejection_reason) or '').strip()

            with transaction.atomic():
                category = serializer.save()
                if 'approval_status' in data and next_status != prev_status:
                    if next_status == 'APPROVED':
                        _, err_resp = _apply_category_approval(category, approve_ancestors=approve_ancestors)
                        if err_resp is not None:
                            transaction.set_rollback(True)
                            return err_resp
                    elif next_status == 'REJECTED':
                        _, err_resp = _apply_category_rejection(category, reason=next_reason, reviewer=user)
                        if err_resp is not None:
                            transaction.set_rollback(True)
                            return err_resp
                    elif next_status == 'PENDING':
                        descendant_ids = category.get_descendant_ids()
                        if descendant_ids and Category.objects.filter(
                            id__in=descendant_ids, approval_status='APPROVED', is_active=True
                        ).exists():
                            transaction.set_rollback(True)
                            return Response(
                                {'error': 'Cannot move a category with active approved subcategories back to pending.'},
                                status=status.HTTP_400_BAD_REQUEST,
                            )
                elif category.approval_status == 'APPROVED' and category.rejection_reason:
                    category.rejection_reason = ''
                    category.save(update_fields=['rejection_reason', 'updated_at'])

            _invalidate_category_caches()
            return Response(CategorySerializer(category, context=self._serializer_context(request)).data)

        # Seller editing their own non-approved (PENDING or REJECTED) category updates & resubmits directly
        if category.owner_id == user.id and category.approval_status in ('PENDING', 'REJECTED'):
            new_parent = category.parent
            if 'parent' in request.data:
                new_parent, err_resp = _resolve_parent_or_error(
                    request.data.get('parent'), instance=category, user=user
                )
                if err_resp is not None:
                    return err_resp

            new_name = category.name
            if 'name' in request.data:
                new_name = (request.data.get('name') or '').strip()
                if not new_name:
                    return Response({'error': 'Category name is required.'}, status=status.HTTP_400_BAD_REQUEST)

            err_resp = _validate_unique_name_or_error(new_name, new_parent, exclude_id=category.id)
            if err_resp is not None:
                return err_resp

            name_changed = new_name != category.name
            category.parent = new_parent
            category.name = new_name
            if name_changed and not category.products.exists():
                category.slug = ''
            if 'description' in request.data:
                category.description = (request.data.get('description') or '').strip()
            if 'icon' in request.data:
                category.icon = (request.data.get('icon') or '').strip()[:50]
            if 'is_active' in request.data:
                category.is_active = _parse_bool(request.data.get('is_active'))
            try:
                img_provided, img_data = _extract_category_image_update(request)
                if img_provided:
                    category.image_data = img_data
            except Exception:
                return Response({'error': 'Invalid category image format.'}, status=status.HTTP_400_BAD_REQUEST)

            category.approval_status = 'PENDING'
            category.rejection_reason = ''
            try:
                category.full_clean(exclude=['slug'] if not category.slug else None)
            except DjangoValidationError as exc:
                return Response({'error': _extract_validation_message(exc)}, status=status.HTTP_400_BAD_REQUEST)
            category.save()
            return Response(
                {
                    **CategorySerializer(category, context=self._serializer_context(request)).data,
                    'message': 'Category updated and resubmitted for admin approval.',
                },
                status=status.HTTP_200_OK,
            )

        if category.approval_status != 'APPROVED':
            return Response(
                {'error': 'Only approved categories can receive change requests.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Seller proposing edits to an APPROVED category creates a diff-only CategoryChangeRequest
        proposed = {}
        target_parent = category.parent
        if 'parent' in request.data:
            parent_obj, err_resp = _resolve_parent_or_error(
                request.data.get('parent'), instance=category, user=user
            )
            if err_resp is not None:
                return err_resp
            if parent_obj is not None and parent_obj.approval_status != 'APPROVED':
                return Response(
                    {'error': 'An approved category cannot be moved under a pending parent category.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            new_parent_id = str(parent_obj.id) if parent_obj else None
            cur_parent_id = str(category.parent_id) if category.parent_id else None
            if new_parent_id != cur_parent_id:
                proposed['parent'] = new_parent_id
                target_parent = parent_obj

        target_name = category.name
        if 'name' in request.data:
            new_name = (request.data.get('name') or '').strip()
            if not new_name:
                return Response({'error': 'Category name is required.'}, status=status.HTTP_400_BAD_REQUEST)
            if new_name != category.name:
                proposed['name'] = new_name
                target_name = new_name

        if 'parent' in proposed or 'name' in proposed:
            err_resp = _validate_unique_name_or_error(target_name, target_parent, exclude_id=category.id)
            if err_resp is not None:
                return err_resp

        if 'description' in request.data:
            new_desc = (request.data.get('description') or '').strip()
            if new_desc != (category.description or '').strip():
                proposed['description'] = new_desc

        if 'icon' in request.data:
            new_icon = (request.data.get('icon') or '').strip()[:50]
            if new_icon != (category.icon or '').strip():
                proposed['icon'] = new_icon

        if 'is_active' in request.data:
            new_active = _parse_bool(request.data.get('is_active'))
            if new_active != bool(category.is_active):
                proposed['is_active'] = new_active

        if not proposed:
            return Response(
                {'error': 'No changes proposed compared to the current category.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if CategoryChangeRequest.objects.filter(
            category=category, requested_by=user, change_type='EDIT', status='PENDING'
        ).exists():
            return Response(
                {'error': 'You already have a pending edit request for this category. Wait for admin review first.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        change_req = CategoryChangeRequest.objects.create(
            category=category,
            category_name_snapshot=category.name,
            requested_by=user,
            change_type='EDIT',
            proposed_changes=proposed,
        )
        return Response({
            'message': 'Edit request submitted for admin approval.',
            'change_request_id': str(change_req.id),
        }, status=status.HTTP_202_ACCEPTED)

    def partial_update(self, request, *args, **kwargs):
        kwargs['partial'] = True
        return self.update(request, *args, **kwargs)

    def _snapshot_and_close_pending_crs(self, category_ids, reviewer, reason):
        for cr in CategoryChangeRequest.objects.filter(category_id__in=category_ids).select_related('category'):
            update_fields = []
            if cr.category and not cr.category_name_snapshot:
                cr.category_name_snapshot = cr.category.name
                update_fields.append('category_name_snapshot')
            if cr.status == 'PENDING' and reviewer is not None:
                cr.status = 'REJECTED'
                cr.rejection_reason = reason
                cr.reviewed_by = reviewer
                cr.reviewed_at = timezone.now()
                update_fields.extend(['status', 'rejection_reason', 'reviewed_by', 'reviewed_at'])
            if update_fields:
                cr.save(update_fields=update_fields)

    def _create_delete_change_request(self, category, user):
        if CategoryChangeRequest.objects.filter(
            category=category, change_type='DELETE', status='PENDING'
        ).exists():
            return Response(
                {'error': 'A delete request for this category is already pending admin review.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        change_req = CategoryChangeRequest.objects.create(
            category=category,
            category_name_snapshot=category.name,
            requested_by=user,
            change_type='DELETE',
        )
        return Response({
            'message': 'Delete request submitted for admin approval.',
            'change_request_id': str(change_req.id),
        }, status=status.HTTP_202_ACCEPTED)

    def _remove_category_with_options(self, request, category):
        user = request.user
        is_admin = getattr(user, 'role', None) == 'ADMIN'
        can_delete_directly = is_admin or (
            category.owner_id == user.id and category.approval_status in ('PENDING', 'REJECTED')
        )
        if not can_delete_directly:
            if category.approval_status == 'APPROVED':
                return self._create_delete_change_request(category, user)
            return Response({'error': 'You do not have permission to delete this category.'}, status=status.HTTP_403_FORBIDDEN)

        raw_data = request.data if isinstance(request.data, dict) else {}
        mode = (raw_data.get('mode') or request.query_params.get('mode') or 'delete').strip().lower()
        if mode == 'deactivate':
            category.is_active = False
            category.save(update_fields=['is_active', 'updated_at'])
            _invalidate_category_caches()
            return Response(
                {
                    'message': f'Category "{category.name}" was marked inactive.',
                    'is_active': False,
                    'deleted': False,
                },
                status=status.HTTP_200_OK,
            )

        subcategory_action = (
            raw_data.get('subcategory_action') or request.query_params.get('subcategory_action') or 'promote'
        ).strip().lower()
        if subcategory_action not in ('promote', 'move', 'delete_all'):
            return Response(
                {'error': 'Invalid subcategory_action. Must be "promote", "move", or "delete_all".'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        direct_children = list(category.subcategories.select_related('parent').all())
        descendant_ids = category.get_descendant_ids() if direct_children else set()
        affected_cat_ids = (
            ({category.id} | descendant_ids) if (direct_children and subcategory_action == 'delete_all') else {category.id}
        )

        if not is_admin and direct_children:
            if subcategory_action == 'delete_all':
                if Category.objects.filter(id__in=descendant_ids).exclude(
                    owner=user, approval_status__in=('PENDING', 'REJECTED')
                ).exists():
                    return Response(
                        {'error': 'You can only cascade-delete your own unapproved subcategories.'},
                        status=status.HTTP_403_FORBIDDEN,
                    )
            elif any(child.owner_id != user.id and child.approval_status != 'APPROVED' for child in direct_children):
                return Response(
                    {'error': 'Subcategories owned by other users must be moved by an administrator.'},
                    status=status.HTTP_403_FORBIDDEN,
                )

        target_id = raw_data.get('target_category_id') or request.query_params.get('target_category_id')
        target = None
        if target_id:
            try:
                target = Category.objects.get(id=target_id)
            except (Category.DoesNotExist, ValueError, TypeError):
                return Response({'error': 'Target category not found.'}, status=status.HTTP_404_NOT_FOUND)
            if target.id == category.id or target.id in descendant_ids:
                return Response(
                    {'error': 'Target category cannot be the category being deleted or its subcategory.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if not target.is_active or target.approval_status == 'REJECTED':
                return Response(
                    {'error': 'Target category must be active and not rejected.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if not is_admin and target.approval_status != 'APPROVED' and target.owner_id != user.id:
                return Response(
                    {'error': 'Cannot move items into another seller’s unapproved category.'},
                    status=status.HTTP_403_FORBIDDEN,
                )

        products_qs = Product.objects.filter(category_id__in=affected_cat_ids)
        product_count = products_qs.count()
        if product_count > 0:
            if not is_admin and products_qs.exclude(seller=user).exists():
                return Response(
                    {'error': 'This category contains products from other sellers. Ask an administrator to reassign them.'},
                    status=status.HTTP_403_FORBIDDEN,
                )
            if target is None:
                return Response(
                    {
                        'error': f'Category "{category.name}" has {product_count} product(s). Select a destination category to move them before deleting.',
                        'code': 'requires_target',
                        'product_count': product_count,
                        'subcategory_count': len(direct_children),
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

        if direct_children:
            if subcategory_action == 'move':
                if target is None:
                    return Response(
                        {'error': 'Select a destination category to move subcategories into.'},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                for child in direct_children:
                    try:
                        validate_category_parent(child, target, user=user)
                        validate_unique_category_name(child.name, target, exclude_id=child.id)
                    except DRFValidationError as exc:
                        return Response({'error': _extract_validation_message(exc)}, status=status.HTTP_400_BAD_REQUEST)
            elif subcategory_action == 'promote':
                for child in direct_children:
                    err_resp = _validate_unique_name_or_error(child.name, category.parent, exclude_id=child.id)
                    if err_resp is not None:
                        return err_resp

        cat_name = category.name
        with transaction.atomic():
            self._snapshot_and_close_pending_crs(
                affected_cat_ids,
                reviewer=user,
                reason=f'Category "{cat_name}" was deleted.',
            )
            moved_products = products_qs.update(category=target) if product_count > 0 else 0
            if direct_children:
                if subcategory_action == 'promote':
                    for child in direct_children:
                        child.parent = category.parent
                        child.save()
                elif subcategory_action == 'move':
                    for child in direct_children:
                        child.parent = target
                        child.save()
                elif subcategory_action == 'delete_all':
                    Category.objects.filter(id__in=descendant_ids).delete()
            category.delete()

        _invalidate_category_caches()
        return Response(
            {
                'deleted': True,
                'moved_products': moved_products,
                'subcategory_action': subcategory_action if direct_children else None,
                'message': f'Category "{cat_name}" deleted permanently.',
            },
            status=status.HTTP_200_OK,
        )

    def destroy(self, request, *args, **kwargs):
        if not self._auth_ok(request):
            return Response({'error': 'Forbidden'}, status=status.HTTP_403_FORBIDDEN)

        user = request.user
        is_admin = getattr(user, 'role', None) == 'ADMIN'
        category = self.get_object()

        raw_data = request.data if isinstance(request.data, dict) else {}
        has_explicit_options = bool(
            raw_data.get('mode')
            or request.query_params.get('mode')
            or raw_data.get('target_category_id')
            or request.query_params.get('target_category_id')
            or raw_data.get('subcategory_action')
            or request.query_params.get('subcategory_action')
        )
        if has_explicit_options:
            return self._remove_category_with_options(request, category)

        # Admins, or sellers deleting their own unapproved (PENDING/REJECTED) drafts
        can_delete_directly = is_admin or (
            category.owner_id == user.id and category.approval_status in ('PENDING', 'REJECTED')
        )
        if can_delete_directly:
            has_products = category.products.exists()
            has_children = category.subcategories.exists()
            if has_products or has_children:
                category.is_active = False
                category.save()
                _invalidate_category_caches()
                return Response(
                    {
                        'message': 'Category has associated products or subcategories and was marked inactive.',
                        'is_active': False,
                    },
                    status=status.HTTP_200_OK,
                )
            self._snapshot_and_close_pending_crs(
                {category.id},
                reviewer=user,
                reason=f'Category "{category.name}" was deleted.',
            )
            category.delete()
            _invalidate_category_caches()
            return Response(status=status.HTTP_204_NO_CONTENT)

        return self._create_delete_change_request(category, user)

    @action(detail=True, methods=['post'], url_path='remove')
    def remove(self, request, pk=None):
        """
        POST /catalog/admin/categories/{id}/remove/
        Safely delete a category, reassigning associated products and promoting/moving/deleting subcategories.
        """
        if not self._auth_ok(request):
            return Response({'error': 'Forbidden'}, status=status.HTTP_403_FORBIDDEN)
        category = self.get_object()
        return self._remove_category_with_options(request, category)

    @action(detail=False, methods=['post'], url_path='reorder')
    def reorder(self, request):
        """POST /catalog/admin/categories/reorder/ — Admin bulk display_order update."""
        if not self._auth_ok(request) or getattr(request.user, 'role', None) != 'ADMIN':
            return Response({'error': 'Only administrators can reorder categories.'}, status=status.HTTP_403_FORBIDDEN)

        orders = request.data.get('orders')
        if not isinstance(orders, list):
            return Response({'error': '"orders" must be a list of {id, display_order} items.'}, status=status.HTTP_400_BAD_REQUEST)

        updated = 0
        with transaction.atomic():
            for item in orders:
                cat_id = item.get('id') if isinstance(item, dict) else None
                if not cat_id:
                    continue
                try:
                    order_val = max(0, int(item.get('display_order', 0)))
                except (TypeError, ValueError):
                    return Response({'error': f'Invalid display_order for category {cat_id}.'}, status=status.HTTP_400_BAD_REQUEST)
                updated += Category.objects.filter(id=cat_id).update(display_order=order_val)

        _invalidate_category_caches()
        return Response({'updated': updated, 'status': 'Categories reordered successfully.'}, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post'], url_path='reassign-products')
    def reassign_products(self, request, pk=None):
        """
        POST /catalog/admin/categories/{id}/reassign-products/
        Admin bulk-moves products from this category (optionally including subcategories)
        into target_category_id, and optionally archives the empty source category.
        """
        if not self._auth_ok(request) or getattr(request.user, 'role', None) != 'ADMIN':
            return Response({'error': 'Only administrators can reassign products.'}, status=status.HTTP_403_FORBIDDEN)

        source = self.get_object()
        target_id = request.data.get('target_category_id')
        if not target_id:
            return Response({'error': 'target_category_id is required.'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            target = Category.objects.get(id=target_id)
        except (Category.DoesNotExist, ValueError, TypeError):
            return Response({'error': 'Target category not found.'}, status=status.HTTP_404_NOT_FOUND)

        if target.id == source.id:
            return Response({'error': 'Source and target categories must differ.'}, status=status.HTTP_400_BAD_REQUEST)
        if not target.is_active or target.approval_status == 'REJECTED':
            return Response({'error': 'Target category must be active and not rejected.'}, status=status.HTTP_400_BAD_REQUEST)

        include_subcategories = bool(request.data.get('include_subcategories', False))
        archive_source = bool(request.data.get('archive_source', False))

        source_ids = {source.id}
        if include_subcategories:
            source_ids |= source.get_descendant_ids()
            if target.id in source_ids:
                return Response({'error': 'Target category cannot be a subcategory being archived.'}, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            moved_count = Product.objects.filter(category_id__in=source_ids).update(category=target)
            if archive_source:
                Category.objects.filter(id__in=source_ids).update(is_active=False)

        _invalidate_category_caches()
        return Response(
            {
                'reassigned_count': moved_count,
                'target_category_id': str(target.id),
                'archived_source': archive_source,
            },
            status=status.HTTP_200_OK,
        )


class _AdminOnlyCategoryActionMixin(APIView):
    """Shared admin guard for category & change-request moderation views."""
    permission_classes = [IsAdminOrSeller]

    def _require_admin(self, request):
        user = getattr(request, 'user', None)
        return bool(user and user.is_authenticated and getattr(user, 'role', None) == 'ADMIN')


def _apply_category_rejection(category, reason, reviewer):
    descendant_ids = category.get_descendant_ids()
    if descendant_ids and Category.objects.filter(
        id__in=descendant_ids, approval_status='APPROVED', is_active=True
    ).exists():
        return None, Response(
            {'error': 'Cannot reject a category that has active approved subcategories. Reassign or deactivate them first.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    cleaned_reason = (reason or '').strip()
    with transaction.atomic():
        category.approval_status = 'REJECTED'
        category.rejection_reason = cleaned_reason
        category.save()

        if descendant_ids:
            child_reason = (
                f'Parent category "{category.name}" was rejected: {cleaned_reason}'
                if cleaned_reason
                else f'Parent category "{category.name}" was rejected.'
            )
            Category.objects.filter(id__in=descendant_ids, approval_status='PENDING').update(
                approval_status='REJECTED',
                rejection_reason=child_reason,
            )

        affected_ids = {category.id} | descendant_ids
        CategoryChangeRequest.objects.filter(category_id__in=affected_ids, status='PENDING').update(
            status='REJECTED',
            rejection_reason=cleaned_reason or 'Category was rejected.',
            reviewed_by=reviewer,
            reviewed_at=timezone.now(),
        )

    return category, None


def _apply_category_approval(category, approve_ancestors=False):
    ancestors = category.get_ancestors(include_self=False)
    for anc in ancestors:
        if anc.approval_status == 'REJECTED':
            return None, Response(
                {'error': f'Cannot approve "{category.name}" while parent/ancestor "{anc.name}" is rejected.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not anc.is_active:
            return None, Response(
                {'error': f'Cannot approve "{category.name}" while ancestor "{anc.name}" is inactive.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

    pending_ancestors = [anc for anc in ancestors if anc.approval_status == 'PENDING']
    if pending_ancestors and not approve_ancestors:
        return None, Response(
            {
                'error': f'Parent category "{pending_ancestors[-1].name}" must be approved first.',
                'code': 'pending_parent',
                'pending_ancestor_ids': [str(a.id) for a in pending_ancestors],
                'pending_ancestor_names': [a.name for a in pending_ancestors],
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    err_resp = _validate_unique_name_or_error(category.name, category.parent, exclude_id=category.id)
    if err_resp is not None:
        return None, err_resp

    with transaction.atomic():
        if approve_ancestors:
            for anc in pending_ancestors:
                anc_err = _validate_unique_name_or_error(anc.name, anc.parent, exclude_id=anc.id)
                if anc_err is not None:
                    transaction.set_rollback(True)
                    return None, anc_err
                anc.approval_status = 'APPROVED'
                anc.rejection_reason = ''
                anc.save()

        category.approval_status = 'APPROVED'
        category.rejection_reason = ''
        category.save()

    return category, None


def _reject_category_instance(request, pk):
    try:
        category = Category.objects.get(id=pk)
    except Category.DoesNotExist:
        return Response({'error': 'Category not found.'}, status=status.HTTP_404_NOT_FOUND)

    reason = (request.data.get('reason') or '').strip()
    updated, err_resp = _apply_category_rejection(category, reason=reason, reviewer=request.user)
    if err_resp is not None:
        return err_resp

    _invalidate_category_caches()
    return Response(CategorySerializer(updated).data, status=status.HTTP_200_OK)


class CategoryApprovalView(_AdminOnlyCategoryActionMixin):
    """Admin-only: approve or reject a pending category creation."""

    def post(self, request, pk):
        """Approve a pending category (optionally approving pending ancestor chain)."""
        if not self._require_admin(request):
            return Response({'error': 'Only administrators can approve categories.'}, status=status.HTTP_403_FORBIDDEN)
        try:
            category = Category.objects.select_related('parent').get(id=pk)
        except Category.DoesNotExist:
            return Response({'error': 'Category not found.'}, status=status.HTTP_404_NOT_FOUND)

        approve_ancestors = _parse_bool(request.data.get('approve_ancestors', False))
        updated, err_resp = _apply_category_approval(category, approve_ancestors=approve_ancestors)
        if err_resp is not None:
            return err_resp

        _invalidate_category_caches()
        return Response(CategorySerializer(updated).data, status=status.HTTP_200_OK)

    def delete(self, request, pk):
        """Reject a pending category with optional reason."""
        if not self._require_admin(request):
            return Response({'error': 'Only administrators can reject categories.'}, status=status.HTTP_403_FORBIDDEN)
        return _reject_category_instance(request, pk)


class CategoryRejectView(_AdminOnlyCategoryActionMixin):
    """Admin-only: POST endpoint to reject a category with a reason cleanly without DELETE body ambiguity."""

    def post(self, request, pk):
        if not self._require_admin(request):
            return Response({'error': 'Only administrators can reject categories.'}, status=status.HTTP_403_FORBIDDEN)
        return _reject_category_instance(request, pk)


def _change_request_serializer_context():
    lookup = {str(cid): cname for cid, cname in Category.objects.values_list('id', 'name')}
    return {'cat_name_lookup': lookup}


class ChangeRequestListView(generics.ListAPIView):
    """List category change requests (all for admin; own for sellers)."""
    serializer_class = CategoryChangeRequestSerializer
    permission_classes = [IsAdminOrSeller]
    pagination_class = None

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        ctx.update(_change_request_serializer_context())
        return ctx

    def get_queryset(self):
        user = self.request.user
        qs = CategoryChangeRequest.objects.select_related('category', 'requested_by', 'reviewed_by')
        if getattr(user, 'role', None) == 'SELLER':
            qs = qs.filter(requested_by=user)
        status_filter = self.request.query_params.get('status')
        if status_filter:
            qs = qs.filter(status=status_filter)
        return qs


def _reject_change_request_instance(request, pk):
    try:
        cr = CategoryChangeRequest.objects.select_related('category').get(id=pk)
    except CategoryChangeRequest.DoesNotExist:
        return Response({'error': 'Change request not found.'}, status=status.HTTP_404_NOT_FOUND)

    if cr.status != 'PENDING':
        return Response({'error': 'This change request has already been reviewed.'}, status=status.HTTP_400_BAD_REQUEST)

    reason = (request.data.get('reason') or '').strip()
    if cr.category and not cr.category_name_snapshot:
        cr.category_name_snapshot = cr.category.name
    cr.status = 'REJECTED'
    cr.rejection_reason = reason
    cr.reviewed_by = request.user
    cr.reviewed_at = timezone.now()
    cr.save()
    return Response(
        CategoryChangeRequestSerializer(cr, context=_change_request_serializer_context()).data,
        status=status.HTTP_200_OK,
    )


class ChangeRequestApprovalView(_AdminOnlyCategoryActionMixin):
    """Admin-only: approve or reject a category change request (edit/delete)."""

    def post(self, request, pk):
        """Approve a change request — validate & apply the proposed changes safely."""
        if not self._require_admin(request):
            return Response({'error': 'Only administrators can approve change requests.'}, status=status.HTTP_403_FORBIDDEN)
        try:
            cr = CategoryChangeRequest.objects.select_related('category').get(id=pk)
        except CategoryChangeRequest.DoesNotExist:
            return Response({'error': 'Change request not found.'}, status=status.HTTP_404_NOT_FOUND)

        if cr.status != 'PENDING':
            return Response({'error': 'This change request has already been reviewed.'}, status=status.HTTP_400_BAD_REQUEST)

        if cr.category is None:
            return Response({'error': 'Target category no longer exists.'}, status=status.HTTP_400_BAD_REQUEST)

        if cr.change_type == 'EDIT':
            if cr.category.approval_status != 'APPROVED':
                return Response(
                    {'error': 'Edit change requests can only be applied to approved categories.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            proposed = cr.proposed_changes or {}
            target_parent = cr.category.parent
            if 'parent' in proposed:
                parent_obj, err_resp = _resolve_parent_or_error(
                    proposed.get('parent'), instance=cr.category
                )
                if err_resp is not None:
                    return err_resp
                if parent_obj is not None and parent_obj.approval_status != 'APPROVED':
                    return Response(
                        {'error': 'Cannot move an approved category under an unapproved parent.'},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                target_parent = parent_obj

            target_name = cr.category.name
            if 'name' in proposed:
                candidate = (proposed.get('name') or '').strip()
                if not candidate:
                    return Response({'error': 'Proposed category name cannot be empty.'}, status=status.HTTP_400_BAD_REQUEST)
                target_name = candidate

            err_resp = _validate_unique_name_or_error(target_name, target_parent, exclude_id=cr.category.id)
            if err_resp is not None:
                return err_resp

            with transaction.atomic():
                cr.category.parent = target_parent
                cr.category.name = target_name
                if 'description' in proposed:
                    cr.category.description = (proposed.get('description') or '').strip()
                if 'icon' in proposed:
                    cr.category.icon = (proposed.get('icon') or '').strip()[:50]
                if 'is_active' in proposed:
                    cr.category.is_active = _parse_bool(proposed.get('is_active'))
                try:
                    cr.category.full_clean()
                except DjangoValidationError as exc:
                    return Response({'error': _extract_validation_message(exc)}, status=status.HTTP_400_BAD_REQUEST)
                cr.category.save()
                cr.category_name_snapshot = cr.category.name
                cr.status = 'APPROVED'
                cr.reviewed_by = request.user
                cr.reviewed_at = timezone.now()
                cr.save()

            _invalidate_category_caches()
            return Response(
                CategoryChangeRequestSerializer(cr, context=_change_request_serializer_context()).data,
                status=status.HTTP_200_OK,
            )

        if cr.change_type == 'DELETE':
            category = cr.category
            with transaction.atomic():
                cr.category_name_snapshot = category.name
                cr.status = 'APPROVED'
                cr.reviewed_by = request.user
                cr.reviewed_at = timezone.now()
                cr.save()

                if category.products.exists() or category.subcategories.exists():
                    category.is_active = False
                    category.save()
                    CategoryChangeRequest.objects.filter(
                        category=category, status='PENDING', change_type='DELETE'
                    ).exclude(id=cr.id).update(
                        status='REJECTED',
                        rejection_reason='Category was already deactivated by an earlier delete request.',
                        reviewed_by=request.user,
                        reviewed_at=timezone.now(),
                    )
                    ctx = _change_request_serializer_context()
                    resp_data = CategoryChangeRequestSerializer(cr, context=ctx).data
                else:
                    CategoryChangeRequest.objects.filter(
                        category=category, status='PENDING'
                    ).exclude(id=cr.id).update(
                        category_name_snapshot=category.name,
                        status='REJECTED',
                        rejection_reason='Target category was deleted.',
                        reviewed_by=request.user,
                        reviewed_at=timezone.now(),
                    )
                    ctx = _change_request_serializer_context()
                    resp_data = CategoryChangeRequestSerializer(cr, context=ctx).data
                    category.delete()
                    resp_data = {
                        **resp_data,
                        'status': 'approved',
                        'approval_status': 'APPROVED',
                        'detail': 'Category deleted successfully.',
                    }

            _invalidate_category_caches()
            return Response(resp_data, status=status.HTTP_200_OK)

        return Response({'error': 'Unsupported change request type.'}, status=status.HTTP_400_BAD_REQUEST)

    def delete(self, request, pk):
        """Reject a change request with optional reason."""
        if not self._require_admin(request):
            return Response({'error': 'Only administrators can reject change requests.'}, status=status.HTTP_403_FORBIDDEN)
        return _reject_change_request_instance(request, pk)


class ChangeRequestRejectView(_AdminOnlyCategoryActionMixin):
    """Admin-only: POST endpoint to reject a change request with a reason cleanly."""

    def post(self, request, pk):
        if not self._require_admin(request):
            return Response({'error': 'Only administrators can reject change requests.'}, status=status.HTTP_403_FORBIDDEN)
        return _reject_change_request_instance(request, pk)
