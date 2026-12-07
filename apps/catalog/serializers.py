from collections import defaultdict
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import Count, Q
from django.utils.text import slugify
from rest_framework import serializers
from .models import Category, CategoryChangeRequest, Product, ProductImage, Inventory, RestockSubscription
from apps.users.models import User


def build_category_tree_context(only_approved_and_active=True, user=None):
    """
    Preload category hierarchy and recursive product counts in 1 query
    so CategorySerializer avoids N+1 queries.
    """
    qs = Category.objects.select_related('parent', 'owner').annotate(
        direct_active_products=Count('products', filter=Q(products__is_active=True)),
        direct_all_products=Count('products'),
    ).order_by('display_order', 'name')

    all_cats = list(qs)
    by_id = {c.id: c for c in all_cats}
    children_map = defaultdict(list)

    def _visible(cat):
        if only_approved_and_active:
            return cat.is_active and cat.approval_status == 'APPROVED'
        if user is not None and getattr(user, 'role', None) == 'SELLER':
            return cat.approval_status == 'APPROVED' or cat.owner_id == user.id
        return True

    for cat in all_cats:
        if _visible(cat):
            children_map[cat.parent_id].append(cat)

    cumulative_active = {}
    cumulative_all = {}

    def _compute_counts(cat_id, visiting):
        if cat_id in cumulative_active:
            return cumulative_active[cat_id], cumulative_all[cat_id]
        if cat_id in visiting:
            return 0, 0
        visiting.add(cat_id)
        cat = by_id.get(cat_id)
        act = getattr(cat, 'direct_active_products', 0) if cat else 0
        tot = getattr(cat, 'direct_all_products', 0) if cat else 0
        for child in children_map.get(cat_id, []):
            c_act, c_tot = _compute_counts(child.id, visiting)
            act += c_act
            tot += c_tot
        visiting.remove(cat_id)
        cumulative_active[cat_id] = act
        cumulative_all[cat_id] = tot
        return act, tot

    for cat in all_cats:
        _compute_counts(cat.id, set())

    ancestors_map = {}
    for cat in all_cats:
        chain = []
        visited = {cat.id}
        curr_parent_id = cat.parent_id
        while curr_parent_id and curr_parent_id not in visited:
            visited.add(curr_parent_id)
            p = by_id.get(curr_parent_id)
            if not p:
                break
            chain.append({'id': str(p.id), 'name': p.name, 'slug': p.slug})
            curr_parent_id = p.parent_id
        chain.reverse()
        ancestors_map[cat.id] = chain

    return {
        'cat_children_map': dict(children_map),
        'cat_cumulative_active': cumulative_active,
        'cat_cumulative_all': cumulative_all,
        'cat_direct_active': {c.id: getattr(c, 'direct_active_products', 0) for c in all_cats},
        'cat_direct_all': {c.id: getattr(c, 'direct_all_products', 0) for c in all_cats},
        'cat_ancestors_map': ancestors_map,
        'cat_use_all_counts': not only_approved_and_active,
    }


class SellerInfoSerializer(serializers.ModelSerializer):
    """Public seller information."""
    store_name = serializers.SerializerMethodField()
    profile_picture = serializers.SerializerMethodField()
    product_count = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            'id', 'first_name', 'last_name', 'email', 'phone',
            'store_name', 'profile_picture', 'product_count',
            'is_verified', 'created_at'
        ]

    def get_store_name(self, obj):
        name = f"{obj.first_name} {obj.last_name}".strip()
        return name if name else obj.email.split('@')[0]

    def get_profile_picture(self, obj):
        if getattr(obj, 'profile_picture_data', None):
            return obj.profile_picture_data
        if obj.profile_picture:
            try:
                url = obj.profile_picture.url
                request = self.context.get('request')
                if request and not url.startswith('http'):
                    return request.build_absolute_uri(url)
                return url
            except Exception:
                return str(obj.profile_picture)
        return None

    def get_product_count(self, obj):
        if hasattr(obj, 'products'):
            return obj.products.filter(is_active=True).count()
        return 0


def validate_category_parent(category_instance, parent, user=None):
    """Shared cycle, self-reference, status, ownership, and max-depth validation for Category nesting."""
    if parent is None:
        return
    if category_instance and category_instance.id and parent.id == category_instance.id:
        raise serializers.ValidationError({'parent': 'A category cannot be its own parent.'})
    if parent.approval_status == 'REJECTED':
        raise serializers.ValidationError({'parent': 'Cannot nest under a rejected category.'})

    changing_parent = (
        category_instance is None
        or category_instance._state.adding
        or category_instance.parent_id != parent.id
    )
    if changing_parent and not parent.is_active:
        raise serializers.ValidationError({'parent': 'Cannot nest under an inactive category.'})

    if user is not None and getattr(user, 'role', None) == 'SELLER':
        if parent.approval_status != 'APPROVED' and parent.owner_id != user.id:
            raise serializers.ValidationError({'parent': "Cannot nest under another seller's pending category."})

    if category_instance and category_instance.id and not category_instance._state.adding:
        if parent.id in category_instance.get_descendant_ids():
            raise serializers.ValidationError({'parent': 'Cannot assign a descendant category as parent (cycle detected).'})
        subtree_depth = category_instance.get_subtree_max_depth()
    else:
        subtree_depth = 1
    parent_depth = len(parent.get_ancestors(include_self=True))
    if parent_depth + subtree_depth > Category.MAX_DEPTH:
        raise serializers.ValidationError(
            {'parent': f'Maximum category nesting depth is {Category.MAX_DEPTH} levels.'}
        )


def validate_unique_category_name(name, parent, exclude_id=None):
    """Ensure sibling categories under the same parent do not collide case-insensitively."""
    cleaned = (name or '').strip()
    if not cleaned:
        raise serializers.ValidationError({'name': 'Category name is required.'})
    qs = Category.objects.filter(name__iexact=cleaned, parent=parent)
    if exclude_id:
        qs = qs.exclude(id=exclude_id)
    conflict = qs.first()
    if conflict:
        scope = f'under "{parent.name}"' if parent else 'at the top level'
        raise serializers.ValidationError(
            {'name': f'A category named "{conflict.name}" already exists {scope}.'}
        )


class CategorySerializer(serializers.ModelSerializer):
    """Category serializer supporting deep nesting, ancestors, counts, and merchandising metadata."""
    slug = serializers.SlugField(required=False, allow_blank=True)
    subcategories = serializers.SerializerMethodField(read_only=True)
    parent_name = serializers.CharField(source='parent.name', read_only=True)
    ancestors = serializers.SerializerMethodField(read_only=True)
    direct_product_count = serializers.SerializerMethodField(read_only=True)
    product_count = serializers.SerializerMethodField(read_only=True)
    active_product_count = serializers.SerializerMethodField(read_only=True)
    owner_name = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = Category
        fields = [
            'id', 'name', 'slug', 'parent', 'parent_name', 'ancestors', 'subcategories',
            'direct_product_count', 'product_count', 'active_product_count',
            'description', 'icon', 'image_data', 'display_order', 'is_featured',
            'is_active', 'approval_status', 'rejection_reason',
            'owner', 'owner_name', 'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at', 'owner']

    def validate_slug(self, value):
        cleaned = slugify(value or '')
        if not cleaned:
            return ''
        qs = Category.objects.filter(slug=cleaned)
        if self.instance is not None:
            qs = qs.exclude(id=self.instance.id)
        if qs.exists():
            raise serializers.ValidationError('A category with this slug already exists.')
        return cleaned

    def validate(self, attrs):
        parent = attrs.get('parent', getattr(self.instance, 'parent', None))
        req = self.context.get('request')
        user = getattr(req, 'user', None) if req else None
        validate_category_parent(self.instance, parent, user=user)
        if 'name' in attrs or 'parent' in attrs:
            target_name = attrs.get('name', getattr(self.instance, 'name', ''))
            validate_unique_category_name(
                target_name,
                parent,
                exclude_id=self.instance.id if self.instance else None,
            )
        if 'slug' in attrs and not attrs['slug']:
            if self.instance is not None:
                attrs.pop('slug')
        return attrs

    def get_ancestors(self, obj):
        ancestors_map = self.context.get('cat_ancestors_map')
        if ancestors_map is not None and obj.id in ancestors_map:
            return ancestors_map[obj.id]
        return [{'id': str(a.id), 'name': a.name, 'slug': a.slug} for a in obj.get_ancestors(include_self=False)]

    def get_subcategories(self, obj):
        visited = set(self.context.get('_visited_category_ids', ()))
        if obj.id in visited:
            return []
        next_ctx = {**self.context, '_visited_category_ids': visited | {obj.id}}

        children_map = self.context.get('cat_children_map')
        if children_map is not None:
            children = children_map.get(obj.id, [])
            return CategorySerializer(children, many=True, context=next_ctx).data

        if hasattr(obj, 'subcategories'):
            qs = obj.subcategories.all()
            include_unapproved = self.context.get('include_unapproved', False)
            if not include_unapproved:
                qs = qs.filter(is_active=True, approval_status='APPROVED')
            else:
                user = self.context.get('scope_user')
                if user is not None and getattr(user, 'role', None) == 'SELLER':
                    qs = qs.filter(Q(approval_status='APPROVED') | Q(owner=user))
            children = list(qs.order_by('display_order', 'name'))
            if children:
                return CategorySerializer(children, many=True, context=next_ctx).data
        return []

    def _fallback_recursive_count(self, obj, active_only=True):
        ids = {obj.id} | obj.get_descendant_ids()
        qs = Product.objects.filter(category_id__in=ids)
        if active_only:
            qs = qs.filter(is_active=True)
        return qs.count()

    def get_direct_product_count(self, obj):
        use_all = self.context.get('cat_use_all_counts', False)
        key = 'cat_direct_all' if use_all else 'cat_direct_active'
        counts = self.context.get(key)
        if counts is not None and obj.id in counts:
            return counts[obj.id]
        if hasattr(obj, 'products'):
            return obj.products.count() if use_all else obj.products.filter(is_active=True).count()
        return 0

    def get_product_count(self, obj):
        use_all = self.context.get('cat_use_all_counts', False)
        key = 'cat_cumulative_all' if use_all else 'cat_cumulative_active'
        counts = self.context.get(key)
        if counts is not None and obj.id in counts:
            return counts[obj.id]
        return self._fallback_recursive_count(obj, active_only=not use_all)

    def get_active_product_count(self, obj):
        counts = self.context.get('cat_cumulative_active')
        if counts is not None and obj.id in counts:
            return counts[obj.id]
        return self._fallback_recursive_count(obj, active_only=True)

    def get_owner_name(self, obj):
        if obj.owner:
            name = f"{obj.owner.first_name} {obj.owner.last_name}".strip()
            return name if name else obj.owner.email
        return None


class CategoryChangeRequestSerializer(serializers.ModelSerializer):
    """Serializer for category change requests (edit/delete) pending admin approval."""
    category_name = serializers.SerializerMethodField(read_only=True)
    proposed_changes_summary = serializers.SerializerMethodField(read_only=True)
    requested_by_name = serializers.SerializerMethodField(read_only=True)
    reviewed_by_name = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = CategoryChangeRequest
        fields = [
            'id', 'category', 'category_name', 'change_type', 'proposed_changes',
            'proposed_changes_summary', 'status', 'rejection_reason',
            'requested_by', 'requested_by_name', 'created_at', 'reviewed_at',
            'reviewed_by', 'reviewed_by_name',
        ]
        read_only_fields = ['id', 'requested_by', 'created_at', 'reviewed_at', 'reviewed_by']

    def get_category_name(self, obj):
        if obj.category:
            return obj.category.name
        return obj.category_name_snapshot or 'Deleted category'

    def _resolve_parent_label(self, raw_id):
        if not raw_id:
            return 'Top-Level (None)'
        lookup = self.context.get('cat_name_lookup')
        if lookup is not None and str(raw_id) in lookup:
            return lookup[str(raw_id)]
        name = Category.objects.filter(id=raw_id).values_list('name', flat=True).first()
        return name or str(raw_id)

    def get_proposed_changes_summary(self, obj):
        if obj.change_type == 'DELETE':
            return [{'field': 'delete', 'label': 'Action', 'current': 'Active category', 'proposed': 'Delete / Deactivate'}]
        proposed = obj.proposed_changes or {}
        if not isinstance(proposed, dict):
            return []
        labels = {
            'name': 'Name',
            'parent': 'Parent Category',
            'description': 'Description',
            'icon': 'Icon',
            'is_active': 'Active Status',
        }
        cat = obj.category
        summary = []
        for key, new_val in proposed.items():
            if key == 'parent':
                cur_display = self._resolve_parent_label(cat.parent_id) if cat else '—'
                new_display = self._resolve_parent_label(new_val)
            elif key == 'is_active':
                cur_display = ('Active' if cat.is_active else 'Inactive') if cat else '—'
                new_display = 'Active' if new_val else 'Inactive'
            else:
                cur_display = (getattr(cat, key, '') or '—') if cat else '—'
                new_display = new_val if (new_val is not None and new_val != '') else '—'
            summary.append({
                'field': key,
                'label': labels.get(key, key.replace('_', ' ').title()),
                'current': cur_display,
                'proposed': new_display,
            })
        return summary

    def get_requested_by_name(self, obj):
        u = obj.requested_by
        name = f"{u.first_name} {u.last_name}".strip()
        return name if name else u.email

    def get_reviewed_by_name(self, obj):
        if obj.reviewed_by:
            name = f"{obj.reviewed_by.first_name} {obj.reviewed_by.last_name}".strip()
            return name if name else obj.reviewed_by.email
        return None


class ProductImageSerializer(serializers.ModelSerializer):
    """Serializer for product images."""
    image = serializers.SerializerMethodField()

    class Meta:
        model = ProductImage
        fields = ['id', 'image', 'alt_text', 'is_primary', 'order']

    def get_image(self, obj):
        if getattr(obj, 'image_data', None):
            return obj.image_data
        request = self.context.get('request')
        if obj.image:
            try:
                if request:
                    return request.build_absolute_uri(obj.image.url)
                return obj.image.url
            except Exception:
                pass
        return None


class InventorySerializer(serializers.ModelSerializer):
    """Serializer for product variants/inventory."""
    
    class Meta:
        model = Inventory
        fields = ['id', 'sku', 'variant_label', 'quantity_available']


class ProductListSerializer(serializers.ModelSerializer):
    """Optimized serializer for listing products."""
    category_name = serializers.CharField(source='category.name', read_only=True)
    category_slug = serializers.CharField(source='category.slug', read_only=True)
    category_icon = serializers.CharField(source='category.icon', read_only=True)
    currency = serializers.CharField(default='ETB', read_only=True)
    primary_image = serializers.SerializerMethodField()
    images = ProductImageSerializer(many=True, read_only=True)
    seller = SellerInfoSerializer(read_only=True)

    class Meta:
        model = Product
        fields = [
            'id', 'name', 'slug', 'category', 'category_name', 'category_slug', 'category_icon',
            'base_price', 'currency', 'primary_image', 'images', 'average_rating', 'review_count', 'sales_count',
            'seller', 'ranking'
        ]

    def get_primary_image(self, obj):
        image = obj.images.filter(is_primary=True).first() or obj.images.first()
        if image:
            if getattr(image, 'image_data', None):
                return image.image_data
            if image.image:
                try:
                    request = self.context.get('request')
                    if request:
                        return request.build_absolute_uri(image.image.url)
                    return image.image.url
                except Exception:
                    pass
        return None


class ProductDetailSerializer(serializers.ModelSerializer):
    """Detailed serializer for a single product."""
    category = CategorySerializer(read_only=True)
    currency = serializers.CharField(default='ETB', read_only=True)
    images = ProductImageSerializer(many=True, read_only=True)
    variants = InventorySerializer(many=True, read_only=True)
    seller = SellerInfoSerializer(read_only=True)

    class Meta:
        model = Product
        fields = [
            'id', 'name', 'slug', 'category', 'description',
            'base_price', 'currency', 'average_rating', 'review_count', 'sales_count',
            'images', 'variants', 'seller', 'ranking', 'created_at'
        ]


class ProductAdminSerializer(serializers.ModelSerializer):
    currency = serializers.CharField(default='ETB', read_only=True)
    images = ProductImageSerializer(many=True, read_only=True)
    seller_info = SellerInfoSerializer(source='seller', read_only=True)
    seller_id = serializers.PrimaryKeyRelatedField(
        queryset=User.objects.filter(role__in=['SELLER', 'ADMIN']),
        source='seller',
        required=False,
        allow_null=True
    )

    class Meta:
        model = Product
        fields = '__all__'
        read_only_fields = ['slug', 'seller', 'average_rating', 'review_count', 'sales_count', 'created_at', 'updated_at']


class InventoryAdminSerializer(serializers.ModelSerializer):
    class Meta:
        model = Inventory
        fields = '__all__'


class RestockSubscriptionSerializer(serializers.ModelSerializer):
    class Meta:
        model = RestockSubscription
        fields = ['product', 'email']
