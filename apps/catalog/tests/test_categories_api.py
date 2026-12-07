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
