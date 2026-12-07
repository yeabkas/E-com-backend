import pytest
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient
from apps.catalog.models import Category, CategoryChangeRequest
from apps.catalog.tests.factories import CategoryFactory, ProductFactory
from apps.users.models import User
from apps.users.tests.factories import UserFactory


@pytest.mark.django_db
class TestCategoryPublicAPI:

    def setup_method(self):
        self.client = APIClient()
        self.url = reverse('category-list')

    def test_list_categories_as_tree(self):
        electronics = CategoryFactory(name="Electronics", slug="electronics", approval_status='APPROVED')
        CategoryFactory(name="Laptops", slug="laptops", parent=electronics, approval_status='APPROVED')
        CategoryFactory(name="Phones", slug="phones", parent=electronics, approval_status='APPROVED')
        response = self.client.get(self.url)
        assert response.status_code == status.HTTP_200_OK

        results = response.data
        assert len(results) == 1
        assert results[0]['name'] == "Electronics"
        assert len(results[0]['subcategories']) == 2

    def test_only_active_categories_shown(self):
        CategoryFactory(is_active=True, approval_status='APPROVED')
        CategoryFactory(is_active=False, approval_status='APPROVED')
        response = self.client.get(self.url)
        results = response.data
        assert len(results) == 1

    def test_pending_and_rejected_categories_excluded_from_public_list(self):
        CategoryFactory(name="Approved Cat", is_active=True, approval_status='APPROVED')
        CategoryFactory(name="Pending Cat", is_active=True, approval_status='PENDING')
        CategoryFactory(name="Rejected Cat", is_active=True, approval_status='REJECTED')

        response = self.client.get(self.url)
        assert response.status_code == status.HTTP_200_OK
        names = [c['name'] for c in response.data]
        assert "Approved Cat" in names
        assert "Pending Cat" not in names
        assert "Rejected Cat" not in names


@pytest.mark.django_db
class TestCategoryApprovalWorkflow:

    def setup_method(self):
        self.client = APIClient()
        self.admin = UserFactory(role=User.Role.ADMIN)
        self.seller = UserFactory(role=User.Role.SELLER)
        self.other_seller = UserFactory(role=User.Role.SELLER)
        self.admin_cat_url = reverse('admin-category-list')

    def test_seller_create_category_defaults_to_pending(self):
        self.client.force_authenticate(user=self.seller)
        response = self.client.post(self.admin_cat_url, {'name': 'Artisan Shoes'}, format='json')
        assert response.status_code == status.HTTP_201_CREATED

        cat = Category.objects.get(id=response.data['id'])
        assert cat.name == 'Artisan Shoes'
        assert cat.approval_status == 'PENDING'
        assert cat.owner == self.seller

        # Verify not visible on public category list
        public_resp = self.client.get(reverse('category-list'))
        assert not any(c['name'] == 'Artisan Shoes' for c in public_resp.data)

    def test_admin_create_category_defaults_to_approved(self):
        self.client.force_authenticate(user=self.admin)
        response = self.client.post(self.admin_cat_url, {'name': 'Global Fashion'}, format='json')
        assert response.status_code == status.HTTP_201_CREATED

        cat = Category.objects.get(id=response.data['id'])
        assert cat.name == 'Global Fashion'
        assert cat.approval_status == 'APPROVED'

        # Verify immediately visible on public category list
        public_resp = self.client.get(reverse('category-list'))
        assert any(c['name'] == 'Global Fashion' for c in public_resp.data)

    def test_admin_category_list_queryset_scoping(self):
        approved = CategoryFactory(name="Shared Approved", approval_status='APPROVED')
        seller_pending = CategoryFactory(name="Seller Pending", approval_status='PENDING', owner=self.seller)
        other_pending = CategoryFactory(name="Other Pending", approval_status='PENDING', owner=self.other_seller)

        # Seller view
        self.client.force_authenticate(user=self.seller)
        resp = self.client.get(self.admin_cat_url)
        assert resp.status_code == status.HTTP_200_OK
        names = [c['name'] for c in resp.data]
        assert "Shared Approved" in names
        assert "Seller Pending" in names
        assert "Other Pending" not in names

        # Admin view
        self.client.force_authenticate(user=self.admin)
        resp = self.client.get(self.admin_cat_url)
        assert resp.status_code == status.HTTP_200_OK
        admin_names = [c['name'] for c in resp.data]
        assert "Shared Approved" in admin_names
        assert "Seller Pending" in admin_names
        assert "Other Pending" in admin_names

    def test_admin_can_approve_pending_category(self):
        pending_cat = CategoryFactory(name="Handmade Rugs", approval_status='PENDING', owner=self.seller)

        self.client.force_authenticate(user=self.admin)
        approve_url = reverse('category-approve', kwargs={'pk': pending_cat.id})
        response = self.client.post(approve_url)
        assert response.status_code == status.HTTP_200_OK

        pending_cat.refresh_from_db()
        assert pending_cat.approval_status == 'APPROVED'
        assert pending_cat.rejection_reason == ''

    def test_admin_can_reject_pending_category_with_reason(self):
        pending_cat = CategoryFactory(name="Duplicate Electronics", approval_status='PENDING', owner=self.seller)

        self.client.force_authenticate(user=self.admin)
        approve_url = reverse('category-approve', kwargs={'pk': pending_cat.id})
        response = self.client.delete(approve_url, {'reason': 'Category already exists as Electronics'}, format='json')
        assert response.status_code == status.HTTP_200_OK

        pending_cat.refresh_from_db()
        assert pending_cat.approval_status == 'REJECTED'
        assert pending_cat.rejection_reason == 'Category already exists as Electronics'

    def test_seller_cannot_approve_or_reject_category(self):
        cat = CategoryFactory(approval_status='PENDING', owner=self.other_seller)
        approve_url = reverse('category-approve', kwargs={'pk': cat.id})

        self.client.force_authenticate(user=self.seller)
        resp_post = self.client.post(approve_url)
        assert resp_post.status_code == status.HTTP_403_FORBIDDEN

        resp_del = self.client.delete(approve_url, {'reason': 'Hacking'}, format='json')
        assert resp_del.status_code == status.HTTP_403_FORBIDDEN

    def test_seller_editing_approved_category_creates_change_request(self):
        shared_cat = CategoryFactory(name="Original Apparel", approval_status='APPROVED')

        self.client.force_authenticate(user=self.seller)
        detail_url = reverse('admin-category-detail', kwargs={'pk': shared_cat.id})
        response = self.client.patch(detail_url, {'name': 'Proposed Apparel'}, format='json')
        assert response.status_code == status.HTTP_202_ACCEPTED
        assert 'change_request_id' in response.data

        # Category is unchanged
        shared_cat.refresh_from_db()
        assert shared_cat.name == 'Original Apparel'

        # Change request exists
        cr = CategoryChangeRequest.objects.get(id=response.data['change_request_id'])
        assert cr.change_type == 'EDIT'
        assert cr.status == 'PENDING'
        assert cr.proposed_changes == {'name': 'Proposed Apparel'}
        assert cr.requested_by == self.seller

    def test_seller_deleting_approved_category_creates_change_request(self):
        shared_cat = CategoryFactory(name="Summer Gear", approval_status='APPROVED')

        self.client.force_authenticate(user=self.seller)
        detail_url = reverse('admin-category-detail', kwargs={'pk': shared_cat.id})
        response = self.client.delete(detail_url)
        assert response.status_code == status.HTTP_202_ACCEPTED

        # Category still exists
        assert Category.objects.filter(id=shared_cat.id).exists()

        cr = CategoryChangeRequest.objects.filter(category=shared_cat, change_type='DELETE').first()
        assert cr is not None
        assert cr.status == 'PENDING'

    def test_admin_approves_edit_change_request(self):
        cat = CategoryFactory(name="Old Name", approval_status='APPROVED')
        cr = CategoryChangeRequest.objects.create(
            category=cat,
            requested_by=self.seller,
            change_type='EDIT',
            proposed_changes={'name': 'New Valid Name'},
            status='PENDING'
        )

        self.client.force_authenticate(user=self.admin)
        cr_approve_url = reverse('change-request-approve', kwargs={'pk': cr.id})
        response = self.client.post(cr_approve_url)
        assert response.status_code == status.HTTP_200_OK

        cr.refresh_from_db()
        assert cr.status == 'APPROVED'
        cat.refresh_from_db()
        assert cat.name == 'New Valid Name'

    def test_admin_approves_delete_change_request_with_products_marks_inactive(self):
        cat = CategoryFactory(name="Active Shoes", approval_status='APPROVED', is_active=True)
        ProductFactory(category=cat)  # Has products
        cr = CategoryChangeRequest.objects.create(
            category=cat,
            requested_by=self.seller,
            change_type='DELETE',
            status='PENDING'
        )

        self.client.force_authenticate(user=self.admin)
        cr_approve_url = reverse('change-request-approve', kwargs={'pk': cr.id})
        response = self.client.post(cr_approve_url)
        assert response.status_code == status.HTTP_200_OK

        cr.refresh_from_db()
        assert cr.status == 'APPROVED'
        cat.refresh_from_db()
        assert cat.is_active is False

    def test_admin_approves_delete_change_request_without_products_deletes_category(self):
        cat = CategoryFactory(name="Empty Category", approval_status='APPROVED')
        cr = CategoryChangeRequest.objects.create(
            category=cat,
            requested_by=self.seller,
            change_type='DELETE',
            status='PENDING'
        )

        self.client.force_authenticate(user=self.admin)
        cr_approve_url = reverse('change-request-approve', kwargs={'pk': cr.id})
        response = self.client.post(cr_approve_url)
        assert response.status_code == status.HTTP_200_OK
        assert response.data['status'] == 'approved'

        # Category is deleted
        assert not Category.objects.filter(id=cat.id).exists()

    def test_admin_rejects_change_request_with_reason(self):
        cat = CategoryFactory(name="Permanent Name", approval_status='APPROVED')
        cr = CategoryChangeRequest.objects.create(
            category=cat,
            requested_by=self.seller,
            change_type='EDIT',
            proposed_changes={'name': 'Spam Name'},
            status='PENDING'
        )

        self.client.force_authenticate(user=self.admin)
        cr_approve_url = reverse('change-request-approve', kwargs={'pk': cr.id})
        response = self.client.delete(cr_approve_url, {'reason': 'Misleading title'}, format='json')
        assert response.status_code == status.HTTP_200_OK

        cr.refresh_from_db()
        assert cr.status == 'REJECTED'
        assert cr.rejection_reason == 'Misleading title'

        cat.refresh_from_db()
        assert cat.name == 'Permanent Name'


@pytest.mark.django_db
class TestCategoryImprovements:

    def setup_method(self):
        self.client = APIClient()
        self.admin = UserFactory(role=User.Role.ADMIN)
        self.seller = UserFactory(role=User.Role.SELLER)
        self.other_seller = UserFactory(role=User.Role.SELLER)

    def test_pending_and_rejected_subcategories_excluded_from_public_and_other_seller(self):
        root = CategoryFactory(name='Root Cat', slug='root-cat', approval_status='APPROVED')
        CategoryFactory(name='Approved Sub', slug='approved-sub', parent=root, approval_status='APPROVED')
        CategoryFactory(name='Pending Sub', slug='pending-sub', parent=root, approval_status='PENDING', owner=self.seller)
        CategoryFactory(name='Rejected Sub', slug='rejected-sub', parent=root, approval_status='REJECTED', owner=self.seller)

        public_resp = self.client.get(reverse('category-list'))
        assert public_resp.status_code == status.HTTP_200_OK
        sub_names = [s['name'] for s in public_resp.data[0]['subcategories']]
        assert sub_names == ['Approved Sub']

        # Another seller must not see seller's pending/rejected subcategory inside parent's subcategories
        self.client.force_authenticate(user=self.other_seller)
        other_resp = self.client.get(reverse('admin-category-list'))
        assert other_resp.status_code == status.HTTP_200_OK
        root_item = next(c for c in other_resp.data if c['id'] == str(root.id))
        assert [s['name'] for s in root_item['subcategories']] == ['Approved Sub']

    def test_public_post_categories_respects_seller_approval(self):
        self.client.force_authenticate(user=self.seller)
        resp = self.client.post(reverse('category-list'), {'name': 'Direct Seller Cat'}, format='json')
        assert resp.status_code == status.HTTP_201_CREATED
        cat = Category.objects.get(id=resp.data['id'])
        assert cat.approval_status == 'PENDING'
        assert cat.owner == self.seller

    def test_cycle_and_max_depth_validation(self):
        self.client.force_authenticate(user=self.admin)
        l1 = CategoryFactory(name='L1', slug='l1')
        l2 = CategoryFactory(name='L2', slug='l2', parent=l1)
        l3 = CategoryFactory(name='L3', slug='l3', parent=l2)

        # Depth 4 rejected
        depth4 = self.client.post(reverse('admin-category-list'), {'name': 'L4', 'parent': str(l3.id)}, format='json')
        assert depth4.status_code == status.HTTP_400_BAD_REQUEST

        # Self-parent rejected
        self_resp = self.client.patch(
            reverse('admin-category-detail', kwargs={'pk': l1.id}),
            {'parent': str(l1.id)},
            format='json',
        )
        assert self_resp.status_code == status.HTTP_400_BAD_REQUEST

        # Cycle L1 -> L3 rejected
        cycle_resp = self.client.patch(
            reverse('admin-category-detail', kwargs={'pk': l1.id}),
            {'parent': str(l3.id)},
            format='json',
        )
        assert cycle_resp.status_code == status.HTTP_400_BAD_REQUEST

    def test_deleting_parent_with_subcategories_marks_inactive_instead_of_orphaning(self):
        self.client.force_authenticate(user=self.admin)
        parent = CategoryFactory(name='Parent', slug='parent', is_active=True)
        child = CategoryFactory(name='Child', slug='child', parent=parent, is_active=True)

        resp = self.client.delete(reverse('admin-category-detail', kwargs={'pk': parent.id}))
        assert resp.status_code == status.HTTP_200_OK
        parent.refresh_from_db()
        child.refresh_from_db()
        assert parent.is_active is False
        assert child.parent_id == parent.id

    def test_seller_can_edit_and_resubmit_rejected_category(self):
        rejected = CategoryFactory(
            name='Vague Name',
            slug='vague-name',
            owner=self.seller,
            approval_status='REJECTED',
            rejection_reason='Too broad',
        )
        self.client.force_authenticate(user=self.seller)
        resp = self.client.patch(
            reverse('admin-category-detail', kwargs={'pk': rejected.id}),
            {'name': 'Specific Leather Bags', 'icon': '👜'},
            format='json',
        )
        assert resp.status_code == status.HTTP_200_OK
        rejected.refresh_from_db()
        assert rejected.name == 'Specific Leather Bags'
        assert rejected.icon == '👜'
        assert rejected.approval_status == 'PENDING'
        assert rejected.rejection_reason == ''

    def test_recursive_counts_detail_and_ancestors(self):
        electronics = CategoryFactory(name='Electronics', slug='elec-count', display_order=1, is_featured=True)
        computers = CategoryFactory(name='Computers', slug='comp-count', parent=electronics)
        laptops = CategoryFactory(name='Laptops', slug='lap-count', parent=computers)
        ProductFactory(category=laptops, is_active=True)
        ProductFactory(category=laptops, is_active=False)  # draft shouldn't count in public active count

        detail_resp = self.client.get(reverse('category-detail', kwargs={'slug': 'lap-count'}))
        assert detail_resp.status_code == status.HTTP_200_OK
        assert [a['name'] for a in detail_resp.data['ancestors']] == ['Electronics', 'Computers']
        assert detail_resp.data['product_count'] == 1

        list_resp = self.client.get(reverse('category-list'))
        elec_data = next(c for c in list_resp.data if c['slug'] == 'elec-count')
        assert elec_data['product_count'] == 1
        assert elec_data['direct_product_count'] == 0

    def test_reorder_and_reassign_products(self):
        c1 = CategoryFactory(name='Alpha', slug='alpha', display_order=5)
        c2 = CategoryFactory(name='Beta', slug='beta', display_order=10)
        p1 = ProductFactory(category=c1)
        p2 = ProductFactory(category=c1)

        self.client.force_authenticate(user=self.seller)
        assert self.client.post(
            reverse('admin-category-reorder'),
            {'orders': [{'id': str(c1.id), 'display_order': 2}]},
            format='json',
        ).status_code == status.HTTP_403_FORBIDDEN

        self.client.force_authenticate(user=self.admin)
        reorder_resp = self.client.post(
            reverse('admin-category-reorder'),
            {'orders': [{'id': str(c1.id), 'display_order': 2}, {'id': str(c2.id), 'display_order': 1}]},
            format='json',
        )
        assert reorder_resp.status_code == status.HTTP_200_OK
        c1.refresh_from_db()
        c2.refresh_from_db()
        assert c1.display_order == 2
        assert c2.display_order == 1

        reassign_resp = self.client.post(
            reverse('admin-category-reassign-products', kwargs={'pk': c1.id}),
            {'target_category_id': str(c2.id), 'archive_source': True},
            format='json',
        )
        assert reassign_resp.status_code == status.HTTP_200_OK
        assert reassign_resp.data['reassigned_count'] == 2
        p1.refresh_from_db()
        p2.refresh_from_db()
        c1.refresh_from_db()
        assert p1.category_id == c2.id
        assert p2.category_id == c2.id
        assert c1.is_active is False

    def test_reject_category_via_post_cascades_pending_children(self):
        self.client.force_authenticate(user=self.seller)
        parent_resp = self.client.post(reverse('admin-category-list'), {'name': 'Mod Parent'}, format='json')
        parent_id = parent_resp.data['id']
        child_resp = self.client.post(
            reverse('admin-category-list'),
            {'name': 'Mod Child', 'parent': parent_id},
            format='json',
        )
        child_id = child_resp.data['id']

        self.client.force_authenticate(user=self.admin)
        reject_resp = self.client.post(
            reverse('category-reject', kwargs={'pk': parent_id}),
            {'reason': 'Duplicate department'},
            format='json',
        )
        assert reject_resp.status_code == status.HTTP_200_OK
        parent = Category.objects.get(id=parent_id)
        child = Category.objects.get(id=child_id)
        assert parent.approval_status == 'REJECTED'
        assert parent.rejection_reason == 'Duplicate department'
        assert child.approval_status == 'REJECTED'
        assert 'Mod Parent' in child.rejection_reason

        # Cannot approve child while parent is rejected
        bad_app = self.client.post(reverse('category-approve', kwargs={'pk': child_id}), {}, format='json')
        assert bad_app.status_code == status.HTTP_400_BAD_REQUEST

    def test_approve_child_requires_approved_parent_unless_approve_ancestors(self):
        self.client.force_authenticate(user=self.seller)
        p = self.client.post(reverse('admin-category-list'), {'name': 'Crafts'}, format='json').data
        c = self.client.post(reverse('admin-category-list'), {'name': 'Pottery', 'parent': p['id']}, format='json').data

        self.client.force_authenticate(user=self.admin)
        first_try = self.client.post(reverse('category-approve', kwargs={'pk': c['id']}), {}, format='json')
        assert first_try.status_code == status.HTTP_400_BAD_REQUEST
        assert first_try.data['code'] == 'pending_parent'
        assert first_try.data['pending_ancestor_ids'] == [p['id']]

        combo_try = self.client.post(
            reverse('category-approve', kwargs={'pk': c['id']}),
            {'approve_ancestors': True},
            format='json',
        )
        assert combo_try.status_code == status.HTTP_200_OK
        assert Category.objects.get(id=p['id']).approval_status == 'APPROVED'
        assert Category.objects.get(id=c['id']).approval_status == 'APPROVED'

    def test_duplicate_sibling_names_and_other_seller_pending_parent_blocked(self):
        CategoryFactory(name='Electronics', slug='electronics-dup', approval_status='APPROVED')
        self.client.force_authenticate(user=self.seller)

        dup_approved = self.client.post(reverse('admin-category-list'), {'name': 'electronics'}, format='json')
        assert dup_approved.status_code == status.HTTP_400_BAD_REQUEST

        pending_a = self.client.post(reverse('admin-category-list'), {'name': 'Unique Niche'}, format='json')
        assert pending_a.status_code == status.HTTP_201_CREATED

        dup_pending = self.client.post(reverse('admin-category-list'), {'name': 'unique niche'}, format='json')
        assert dup_pending.status_code == status.HTTP_400_BAD_REQUEST

        # Other seller cannot nest under seller A's pending category
        self.client.force_authenticate(user=self.other_seller)
        cross_child = self.client.post(
            reverse('admin-category-list'),
            {'name': 'Hijack Child', 'parent': pending_a.data['id']},
            format='json',
        )
        assert cross_child.status_code == status.HTTP_400_BAD_REQUEST

    def test_change_request_diff_only_conflict_guard_and_delete_history_preserved(self):
        existing_elec = CategoryFactory(name='Electronics', slug='elec-cr', approval_status='APPROVED')
        shared = CategoryFactory(name='Wearables', slug='wearables-cr', approval_status='APPROVED', description='Watches')

        self.client.force_authenticate(user=self.seller)
        # No-op edit rejected
        noop = self.client.patch(
            reverse('admin-category-detail', kwargs={'pk': shared.id}),
            {'name': 'Wearables', 'description': 'Watches', 'is_active': True},
            format='json',
        )
        assert noop.status_code == status.HTTP_400_BAD_REQUEST

        # Conflicting rename rejected at submission
        conflict = self.client.patch(
            reverse('admin-category-detail', kwargs={'pk': shared.id}),
            {'name': 'Electronics'},
            format='json',
        )
        assert conflict.status_code == status.HTTP_400_BAD_REQUEST

        # Real diff stores only changed field(s)
        valid_edit = self.client.patch(
            reverse('admin-category-detail', kwargs={'pk': shared.id}),
            {'name': 'Smart Wearables', 'description': 'Watches', 'is_active': True},
            format='json',
        )
        assert valid_edit.status_code == status.HTTP_202_ACCEPTED
        cr = CategoryChangeRequest.objects.get(id=valid_edit.data['change_request_id'])
        assert cr.proposed_changes == {'name': 'Smart Wearables'}

        # Duplicate pending edit rejected
        dup_edit = self.client.patch(
            reverse('admin-category-detail', kwargs={'pk': shared.id}),
            {'name': 'Wearables v2'},
            format='json',
        )
        assert dup_edit.status_code == status.HTTP_400_BAD_REQUEST

        # Reject CR via POST /reject/
        self.client.force_authenticate(user=self.admin)
        rej_cr = self.client.post(
            reverse('change-request-reject', kwargs={'pk': cr.id}),
            {'reason': 'Keep concise'},
            format='json',
        )
        assert rej_cr.status_code == status.HTTP_200_OK
        cr.refresh_from_db()
        assert cr.status == 'REJECTED'
        assert cr.rejection_reason == 'Keep concise'

        # Request delete and verify history survives after category deleted
        self.client.force_authenticate(user=self.seller)
        del_req = self.client.delete(reverse('admin-category-detail', kwargs={'pk': shared.id}))
        assert del_req.status_code == status.HTTP_202_ACCEPTED
        dup_del = self.client.delete(reverse('admin-category-detail', kwargs={'pk': shared.id}))
        assert dup_del.status_code == status.HTTP_400_BAD_REQUEST

        self.client.force_authenticate(user=self.admin)
        app_del = self.client.post(
            reverse('change-request-approve', kwargs={'pk': del_req.data['change_request_id']}),
            {},
            format='json',
        )
        assert app_del.status_code == status.HTTP_200_OK
        assert app_del.data['status'] == 'approved'
        assert not Category.objects.filter(id=shared.id).exists()

        self.client.force_authenticate(user=self.seller)
        history = self.client.get(reverse('change-request-list')).data
        del_hist = next((h for h in history if h['id'] == del_req.data['change_request_id']), None)
        assert del_hist is not None
        assert del_hist['status'] == 'APPROVED'
        assert del_hist['category_name'] == 'Wearables'

    def test_admin_partial_patch_on_category(self):
        cat = CategoryFactory(name='Books', slug='books-patch', is_featured=False)
        self.client.force_authenticate(user=self.admin)
        resp = self.client.patch(
            reverse('admin-category-detail', kwargs={'pk': cat.id}),
            {'is_featured': True},
            format='json',
        )
        assert resp.status_code == status.HTTP_200_OK
        cat.refresh_from_db()
        assert cat.is_featured is True

    def test_remove_category_with_products_and_promoted_subcategories(self):
        dest = CategoryFactory(name='General Gear', slug='general-gear')
        parent = CategoryFactory(name='Outdoor Parent', slug='outdoor-parent')
        child = CategoryFactory(name='Tents', slug='tents', parent=parent)
        prod = ProductFactory(category=parent)

        self.client.force_authenticate(user=self.admin)
        remove_url = reverse('admin-category-remove', kwargs={'pk': parent.id})

        missing_target = self.client.post(remove_url, {'mode': 'delete'}, format='json')
        assert missing_target.status_code == status.HTTP_400_BAD_REQUEST
        assert missing_target.data['code'] == 'requires_target'

        ok_resp = self.client.post(
            remove_url,
            {'mode': 'delete', 'target_category_id': str(dest.id), 'subcategory_action': 'promote'},
            format='json',
        )
        assert ok_resp.status_code == status.HTTP_200_OK
        assert ok_resp.data['deleted'] is True
        assert ok_resp.data['moved_products'] == 1
        assert not Category.objects.filter(id=parent.id).exists()
        prod.refresh_from_db()
        child.refresh_from_db()
        assert prod.category_id == dest.id
        assert child.parent_id is None

    def test_remove_category_cascade_subcategories(self):
        dest = CategoryFactory(name='Archive Dest', slug='archive-dest')
        parent = CategoryFactory(name='Del Parent', slug='del-parent')
        child = CategoryFactory(name='Del Child', slug='del-child', parent=parent)
        prod = ProductFactory(category=child)

        self.client.force_authenticate(user=self.admin)
        resp = self.client.post(
            reverse('admin-category-remove', kwargs={'pk': parent.id}),
            {'mode': 'delete', 'target_category_id': str(dest.id), 'subcategory_action': 'delete_all'},
            format='json',
        )
        assert resp.status_code == status.HTTP_200_OK
        assert not Category.objects.filter(id__in=[parent.id, child.id]).exists()
        prod.refresh_from_db()
        assert prod.category_id == dest.id

    def test_seller_can_remove_own_rejected_category_with_own_products_and_keep_cr_snapshot(self):
        dest = CategoryFactory(name='Bags', slug='bags-dest', approval_status='APPROVED')
        rejected = CategoryFactory(
            name='workwear',
            slug='workwear-rm',
            owner=self.seller,
            approval_status='REJECTED',
            is_active=False,
        )
        own_prod = ProductFactory(category=rejected, seller=self.seller)
        cr = CategoryChangeRequest.objects.create(
            category=rejected,
            requested_by=self.seller,
            change_type='EDIT',
            status='APPROVED',
            proposed_changes={'name': 'workwear'},
        )
        # Simulate pre-0012 row without snapshot
        CategoryChangeRequest.objects.filter(id=cr.id).update(category_name_snapshot='')

        self.client.force_authenticate(user=self.seller)
        resp = self.client.post(
            reverse('admin-category-remove', kwargs={'pk': rejected.id}),
            {'mode': 'delete', 'target_category_id': str(dest.id)},
            format='json',
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data['deleted'] is True
        assert not Category.objects.filter(id=rejected.id).exists()
        own_prod.refresh_from_db()
        assert own_prod.category_id == dest.id
        cr.refresh_from_db()
        assert cr.category is None
        assert cr.category_name_snapshot == 'workwear'

        # Cannot remove if another seller's product is inside
        other_rej = CategoryFactory(name='Mixed Draft', slug='mixed-draft', owner=self.seller, approval_status='REJECTED')
        ProductFactory(category=other_rej, seller=self.other_seller)
        blocked = self.client.post(
            reverse('admin-category-remove', kwargs={'pk': other_rej.id}),
            {'mode': 'delete', 'target_category_id': str(dest.id)},
            format='json',
        )
        assert blocked.status_code == status.HTTP_403_FORBIDDEN

    def test_admin_edit_patch_enforces_approval_parent_and_cascade_rules(self):
        self.client.force_authenticate(user=self.seller)
        p = self.client.post(reverse('admin-category-list'), {'name': 'EditModParent'}, format='json').data
        c = self.client.post(
            reverse('admin-category-list'),
            {'name': 'EditModChild', 'parent': p['id']},
            format='json',
        ).data

        self.client.force_authenticate(user=self.admin)
        # Approving child via PATCH while parent is pending fails cleanly with pending_parent
        blocked = self.client.patch(
            reverse('admin-category-detail', kwargs={'pk': c['id']}),
            {'name': 'EditModChildRenamed', 'approval_status': 'APPROVED'},
            format='json',
        )
        assert blocked.status_code == status.HTTP_400_BAD_REQUEST
        assert blocked.data['code'] == 'pending_parent'
        # Transaction rolled back cleanly (name change didn't persist prematurely)
        assert Category.objects.get(id=c['id']).name == 'EditModChild'

        # Rejecting parent via PATCH cascades to pending child
        rej = self.client.patch(
            reverse('admin-category-detail', kwargs={'pk': p['id']}),
            {'approval_status': 'REJECTED', 'rejection_reason': 'Too generic'},
            format='json',
        )
        assert rej.status_code == status.HTTP_200_OK
        assert Category.objects.get(id=c['id']).approval_status == 'REJECTED'

        # Re-approve parent via PATCH and verify rejection_reason cleared
        app_p = self.client.patch(
            reverse('admin-category-detail', kwargs={'pk': p['id']}),
            {'name': 'EditModParentApproved', 'approval_status': 'APPROVED'},
            format='json',
        )
        assert app_p.status_code == status.HTTP_200_OK
        p_obj = Category.objects.get(id=p['id'])
        assert p_obj.approval_status == 'APPROVED'
        assert p_obj.rejection_reason == ''
