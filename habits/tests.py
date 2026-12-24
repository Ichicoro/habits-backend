import io
import tempfile
from decimal import Decimal
from unittest import mock

from asgiref.sync import sync_to_async
from channels.testing import WebsocketCommunicator
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, TransactionTestCase, override_settings
from PIL import Image
from django.urls import reverse
from rest_framework.authtoken.models import Token

from habits import realtime
from habits.asgi import application
from rest_framework import status
from rest_framework.test import APITestCase, APIClient
from habits.models import (
    User,
    Board,
    BoardUser,
    Habit,
    Expense,
    ExpenseSplit,
    ExpenseCategory,
    PushToken,
)
from habits.serializers import UserSerializer, BoardSerializer, HabitSerializer, ExpenseSerializer
from uuid import uuid4
import random


class UserModelTests(TestCase):
    """Tests for the User model."""

    def create_random_user(self):
        uuid = uuid4().__str__()
        return User.objects.create_user(
            username=uuid,
            email=f"{uuid}@example.com",
            password="testpassword123",
        )

    def setUp(self):
        self.user = User.objects.create_user(
            username="testuser", email="test@example.com", password="testpassword123"
        )

    def test_user_creation(self):
        """Test user creation and attributes."""
        assert self.user.username == "testuser"
        assert self.user.email == "test@example.com"
        assert self.user.is_active is True
        assert self.user.is_staff is False
        assert self.user.is_superuser is False

    def test_user_has_no_default_board(self):
        """Test that no board is created automatically for a new user."""
        board = Board.objects.filter(created_by=self.user).first()
        assert board is None, "A board was unexpectedly created for the user"

    def test_user_string_representation(self):
        """Test the string representation of a user."""
        self.assertEqual(str(self.user.username), "testuser")

    def test_simple_equal_expense(self):
        """Test creating an expense and its splits."""
        board = Board.objects.create(
            name="Test Board", description="A board for testing", created_by=self.user
        )
        BoardUser.objects.create(user=self.user, board=board)
        user2 = self.create_random_user()
        BoardUser.objects.create(user=user2, board=board)

        expense = Expense.objects.create(
            payer=self.user,
            board=board,
            amount=Decimal("100.00"),
            description="Test Expense",
            split_type="equal",
        )

        (expensesplit1, _) = ExpenseSplit.objects.get_or_create(
            expense=expense, user=self.user, share_amount=Decimal("50.00")
        )
        (expensesplit2, _) = ExpenseSplit.objects.get_or_create(
            expense=expense, user=user2, share_amount=Decimal("50.00")
        )

        assert expensesplit1 is not None, "ExpenseSplit for user1 was not created"
        assert expensesplit2 is not None, "ExpenseSplit for user2 was not created"
        assert expensesplit1.share_amount == Decimal("50.00"), "Incorrect share amount for user1"
        assert expensesplit2.share_amount == Decimal("50.00"), "Incorrect share amount for user2"

        assert expense.amount == Decimal("100.00")
        assert expense.splits.count() == 2  # type: ignore

        assert self.user.balance_in_board(board) == Decimal("50.00")
        assert user2.balance_in_board(board) == Decimal("-50.00")

    def test_amount_split_expense(self):
        """Test creating an expense with amount splits."""
        board = Board.objects.create(
            name="Amount Split Board",
            description="Board for amount split testing",
            created_by=self.user,
        )
        BoardUser.objects.create(user=self.user, board=board)
        user2 = self.create_random_user()
        BoardUser.objects.create(user=user2, board=board)

        expense = Expense.objects.create(
            payer=self.user,
            board=board,
            amount=Decimal("120.00"),
            description="Amount Split Expense",
            split_type="amount",
        )

        ExpenseSplit.objects.create(expense=expense, user=self.user, share_amount=Decimal("70.00"))
        ExpenseSplit.objects.create(expense=expense, user=user2, share_amount=Decimal("50.00"))

        expensesplit1 = ExpenseSplit.objects.get(expense=expense, user=self.user)
        expensesplit2 = ExpenseSplit.objects.get(expense=expense, user=user2)

        assert expensesplit1.share_amount == Decimal("70.00"), "Incorrect share amount for user1"
        assert expensesplit2.share_amount == Decimal("50.00"), "Incorrect share amount for user2"

        assert expense.amount == Decimal("120.00")
        assert expense.splits.count() == 2  # type: ignore

        assert self.user.balance_in_board(board) == Decimal("50.00")
        assert user2.balance_in_board(board) == Decimal("-50.00")


class APITests(APITestCase):
    """Tests for the API endpoints."""

    def create_random_user(self):
        uuid = uuid4().__str__()
        return User.objects.create_user(
            username=uuid,
            email=f"{uuid}@example.com",
            password="testpassword123",
        )

    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            username="apiuser", email="api@example.com", password="apipassword123"
        )
        self.client.force_authenticate(user=self.user)

    def test_new_user_has_no_boards(self):
        """Test that a newly registered user has no boards until they create/join one."""
        url = reverse("board-list")
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        boards = response.json()["results"]
        self.assertEqual(len(boards), 0)

    def test_me_includes_is_staff(self):
        url = reverse("user-get-me")
        self.assertFalse(self.client.get(url).json()["is_staff"])
        self.user.is_staff = True
        self.user.save(update_fields=["is_staff"])
        self.assertTrue(self.client.get(url).json()["is_staff"])

    def test_is_staff_is_read_only(self):
        url = reverse("user-detail", args=[self.user.pk])
        self.client.patch(url, {"is_staff": True}, format="json")
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_staff)

    def test_is_staff_not_exposed_on_other_users(self):
        self.assertNotIn("is_staff", UserSerializer(self.create_random_user()).data)

    def test_check_username_available(self):
        url = reverse("user-check-username")
        response = self.client.get(url, {"username": "someone-new"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.json()["available"])

    def test_check_username_taken(self):
        # Checked from another user's perspective, since a user's own
        # username should never count as "taken" against themselves.
        client = APIClient()
        client.force_authenticate(user=self.create_random_user())
        url = reverse("user-check-username")
        response = client.get(url, {"username": "apiuser"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(response.json()["available"])

    def test_check_username_case_insensitive(self):
        client = APIClient()
        client.force_authenticate(user=self.create_random_user())
        url = reverse("user-check-username")
        response = client.get(url, {"username": "APIUSER"})
        self.assertFalse(response.json()["available"])

    def test_check_username_excludes_self(self):
        # The current user's own username should count as available to them.
        self.client.force_authenticate(user=self.user)
        url = reverse("user-check-username")
        response = self.client.get(url, {"username": "apiuser"})
        self.assertTrue(response.json()["available"])

    def test_check_username_unauthenticated_allowed(self):
        client = APIClient()
        url = reverse("user-check-username")
        response = client.get(url, {"username": "apiuser"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(response.json()["available"])

    def test_update_username_collision_rejected(self):
        other = self.create_random_user()
        url = reverse("user-detail", args=[self.user.id])
        response = self.client.patch(url, {"username": other.username}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_update_username_to_own_current_value_allowed(self):
        url = reverse("user-detail", args=[self.user.id])
        response = self.client.patch(url, {"username": "apiuser"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_check_email_taken(self):
        client = APIClient()
        client.force_authenticate(user=self.create_random_user())
        url = reverse("user-check-email")
        response = client.get(url, {"email": "api@example.com"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(response.json()["available"])

    def test_check_email_available(self):
        url = reverse("user-check-email")
        response = self.client.get(url, {"email": "nobody@example.com"})
        self.assertTrue(response.json()["available"])

    def test_check_email_excludes_self(self):
        url = reverse("user-check-email")
        response = self.client.get(url, {"email": "api@example.com"})
        self.assertTrue(response.json()["available"])

    def test_update_email_collision_rejected(self):
        other = self.create_random_user()
        url = reverse("user-detail", args=[self.user.id])
        response = self.client.patch(url, {"email": other.email}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_register_email_collision_rejected(self):
        response = self.client.post(
            "/api/auth/register/",
            {
                "username": "brandnewuser",
                "email": "api@example.com",
                "password": "somepassword123",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_create_and_get_board(self):
        """Test creating a board via the API and retrieving it."""
        url = reverse("board-list")
        response = self.client.post(
            url, {"name": "My Board", "description": "A board"}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.content)
        created = response.json()

        url = reverse("board-detail", args=[created["id"]])
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        board = response.json()
        self.assertEqual(board["name"], "My Board")
        self.assertEqual(board["description"], "A board")
        self.assertEqual(board["created_by"], str(self.user.id))

    def test_user_create_expense(self):
        """Test creating an expense via API."""
        board = Board.objects.create(name="Test Board", created_by=self.user)
        BoardUser.objects.create(user=self.user, board=board)
        user2 = self.create_random_user()
        BoardUser.objects.create(user=user2, board=board)
        url = reverse("board-expenses-list", kwargs={"board_pk": str(board.id)})
        data = {
            "payer_id": str(self.user.id),
            "amount": "200.00",
            "description": "API Created Expense",
            "split_type": "equal",
        }
        response = self.client.post(url, data, format="json")
        assert response.status_code == status.HTTP_201_CREATED, response.content
        expense = response.json()
        assert expense["amount"] == 200.00
        assert expense["description"] == "API Created Expense"
        assert expense["split_type"] == "equal"
        assert len(expense["splits"]) == 2

        # Test creating an expense only for two out of three users
        user3 = self.create_random_user()
        BoardUser.objects.create(user=user3, board=board)
        data = {
            "payer_id": str(self.user.id),
            "amount": "200.00",
            "description": "API Created Expense 2",
            "split_type": "equal",
            "splits": [
                {"user": str(self.user.id)},
                {"user": str(user2.id)},
            ],
        }
        response = self.client.post(url, data, format="json")
        assert response.status_code == status.HTTP_201_CREATED, f"Error: {response.content}"
        expense = response.json()
        assert expense["amount"] == 200.00
        assert expense["description"] == "API Created Expense 2"
        assert expense["split_type"] == "equal"
        assert len(expense["splits"]) == 2

    def test_three_way_percentage_split_sums_to_amount(self):
        """33.33% x3 totals 99.99%, but the shares must still cover the expense."""
        board = Board.objects.create(name="Test Board", created_by=self.user)
        BoardUser.objects.create(user=self.user, board=board)
        user2 = self.create_random_user()
        user3 = self.create_random_user()
        BoardUser.objects.create(user=user2, board=board)
        BoardUser.objects.create(user=user3, board=board)

        url = reverse("board-expenses-list", kwargs={"board_pk": str(board.id)})
        # 284.20 is the interesting one: it floors to 94.72 each and leaves
        # four pennies to spread across three people.
        for amount in ("100.00", "77.77", "0.05", "284.20", "999.99"):
            data = {
                "payer_id": str(self.user.id),
                "amount": amount,
                "description": f"Thirds of {amount}",
                "split_type": "percentage",
                "splits": [
                    {"user": str(u.id), "percentage": "33.33"}
                    for u in (self.user, user2, user3)
                ],
            }
            response = self.client.post(url, data, format="json")
            assert response.status_code == status.HTTP_201_CREATED, response.content
            splits = response.json()["splits"]
            assert len(splits) == 3
            total = sum(Decimal(str(s["share_amount"])) for s in splits)
            assert total == Decimal(amount), f"{amount}: shares sum to {total}"

    def test_payer_absorbs_the_rounding_cent(self):
        """Leftover pennies land on whoever paid, not on whoever sorts first."""
        board = Board.objects.create(name="Test Board", created_by=self.user)
        BoardUser.objects.create(user=self.user, board=board)
        user2 = self.create_random_user()
        user3 = self.create_random_user()
        BoardUser.objects.create(user=user2, board=board)
        BoardUser.objects.create(user=user3, board=board)
        url = reverse("board-expenses-list", kwargs={"board_pk": str(board.id)})

        # Each user pays in turn; the extra cent should follow the payer around
        # rather than always sticking to the first split in the list.
        for payer in (self.user, user2, user3):
            for split_type, extra in (("equal", {}), ("percentage", {"percentage": "33.33"})):
                data = {
                    "payer_id": str(payer.id),
                    "amount": "100.00",
                    "description": f"{split_type} paid by {payer.username}",
                    "split_type": split_type,
                    "splits": [
                        {"user": str(u.id), **extra} for u in (self.user, user2, user3)
                    ],
                }
                response = self.client.post(url, data, format="json")
                assert response.status_code == status.HTTP_201_CREATED, response.content
                splits = response.json()["splits"]
                shares = {s["user"]["id"]: Decimal(str(s["share_amount"])) for s in splits}
                assert sum(shares.values()) == Decimal("100.00")
                assert shares[str(payer.id)] == Decimal("33.34"), (
                    f"{split_type}: payer got {shares[str(payer.id)]}, not the extra cent"
                )

    def test_user_various_expenses(self):
        """Test creating and updating various types of expenses via API."""
        board = Board.objects.create(name="Test Board", created_by=self.user)
        BoardUser.objects.create(user=self.user, board=board)
        user2 = self.create_random_user()
        user3 = self.create_random_user()
        BoardUser.objects.create(user=user2, board=board)
        BoardUser.objects.create(user=user3, board=board)

        # 1. Equal split among three users
        url = reverse("board-expenses-list", kwargs={"board_pk": str(board.id)})
        data_equal = {
            "payer_id": str(self.user.id),
            "amount": "90.00",
            "description": "Equal Split Expense",
            "split_type": "equal",
        }
        response = self.client.post(url, data_equal, format="json")
        assert response.status_code == status.HTTP_201_CREATED
        expense_equal = response.json()
        assert expense_equal["split_type"] == "equal"
        assert len(expense_equal["splits"]) == 3
        assert all(s["share_amount"] == 30.00 for s in expense_equal["splits"]) == True

        # 2. Amount split among three users
        data_amount = {
            "payer_id": str(user2.id),
            "amount": "120.00",
            "description": "Amount Split Expense",
            "split_type": "amount",
            "splits": [
                {"user": str(self.user.id), "share_amount": "40.00"},
                {"user": str(user2.id), "share_amount": "50.00"},
                {"user": str(user3.id), "share_amount": "30.00"},
            ],
        }
        response = self.client.post(url, data_amount, format="json")
        assert response.status_code == status.HTTP_201_CREATED
        expense_amount = response.json()
        assert expense_amount["split_type"] == "amount"
        assert len(expense_amount["splits"]) == 3
        assert sorted([Decimal(s["share_amount"]) for s in expense_amount["splits"]]) == [
            Decimal("30.00"),
            Decimal("40.00"),
            Decimal("50.00"),
        ]

        # 3. Update the amount split expense to change shares
        expense_id = expense_amount["id"]
        url_detail = reverse("expense-detail", kwargs={"id": expense_id})
        update_data = {
            "splits": [
                {"user": str(self.user.id), "share_amount": "60.00"},
                {"user": str(user2.id), "share_amount": "30.00"},
                {"user": str(user3.id), "share_amount": "30.00"},
            ]
        }
        response = self.client.patch(url_detail, update_data, format="json")
        assert response.status_code == status.HTTP_200_OK, f"Error: {response.content}"
        updated_expense = response.json()
        self.assertEqual(
            sorted([Decimal(s["share_amount"]) for s in updated_expense["splits"]]),
            [Decimal("30.00"), Decimal("30.00"), Decimal("60.00")],
        )

        # 4. Create an expense with only two users (custom splits)
        data_custom = {
            "payer_id": str(user3.id),
            "amount": "50.00",
            "description": "Custom Split Expense",
            "split_type": "amount",
            "splits": [
                {"user": str(self.user.id), "share_amount": "20.00"},
                {"user": str(user3.id), "share_amount": "30.00"},
            ],
        }
        response = self.client.post(url, data_custom, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        expense_custom = response.json()
        self.assertEqual(expense_custom["split_type"], "amount")
        self.assertEqual(len(expense_custom["splits"]), 2)
        self.assertEqual(
            sorted([Decimal(s["share_amount"]) for s in expense_custom["splits"]]),
            [Decimal("20.00"), Decimal("30.00")],
        )

    def test_create_expense_category(self):
        """Test creating a board-scoped expense category via the API."""
        board = Board.objects.create(name="Test Board", created_by=self.user)
        BoardUser.objects.create(user=self.user, board=board)
        url = reverse("board-expense-categories-list", kwargs={"board_pk": str(board.id)})
        response = self.client.post(url, {"name": "Groceries", "emoji": "🛒"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.content)
        category = response.json()
        self.assertEqual(category["name"], "Groceries")
        self.assertEqual(category["emoji"], "🛒")
        self.assertEqual(ExpenseCategory.objects.get(id=category["id"]).board_id, board.id)

    def test_create_expense_category_requires_board_membership(self):
        board = Board.objects.create(name="Test Board", created_by=self.user)
        url = reverse("board-expense-categories-list", kwargs={"board_pk": str(board.id)})
        response = self.client.post(url, {"name": "Groceries", "emoji": "🛒"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_expense_category_in_use_flag(self):
        board = Board.objects.create(name="Test Board", created_by=self.user)
        BoardUser.objects.create(user=self.user, board=board)
        category = ExpenseCategory.objects.create(name="Groceries", emoji="🛒", board=board)

        url = reverse("board-detail", args=[str(board.id)])
        response = self.client.get(url)
        categories = {c["id"]: c for c in response.json()["expense_categories"]}
        self.assertFalse(categories[str(category.id)]["in_use"])

        Expense.objects.create(
            board=board,
            payer=self.user,
            amount=Decimal("10.00"),
            description="Milk",
            split_type="equal",
            category=category,
        )
        response = self.client.get(url)
        categories = {c["id"]: c for c in response.json()["expense_categories"]}
        self.assertTrue(categories[str(category.id)]["in_use"])

    def test_delete_unused_expense_category(self):
        board = Board.objects.create(name="Test Board", created_by=self.user)
        BoardUser.objects.create(user=self.user, board=board)
        category = ExpenseCategory.objects.create(name="Groceries", emoji="🛒", board=board)
        url = reverse(
            "board-expense-categories-detail",
            kwargs={"board_pk": str(board.id), "pk": str(category.id)},
        )
        response = self.client.delete(url)
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT, response.content)
        self.assertFalse(ExpenseCategory.objects.filter(id=category.id).exists())

    def test_cannot_delete_in_use_expense_category(self):
        board = Board.objects.create(name="Test Board", created_by=self.user)
        BoardUser.objects.create(user=self.user, board=board)
        category = ExpenseCategory.objects.create(name="Groceries", emoji="🛒", board=board)
        Expense.objects.create(
            board=board,
            payer=self.user,
            amount=Decimal("10.00"),
            description="Milk",
            split_type="equal",
            category=category,
        )
        url = reverse(
            "board-expense-categories-detail",
            kwargs={"board_pk": str(board.id), "pk": str(category.id)},
        )
        response = self.client.delete(url)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertTrue(ExpenseCategory.objects.filter(id=category.id).exists())

    def test_cannot_delete_global_expense_category(self):
        board = Board.objects.create(name="Test Board", created_by=self.user)
        BoardUser.objects.create(user=self.user, board=board)
        global_category = ExpenseCategory.objects.create(name="Other", emoji="💰", board=None)
        url = reverse(
            "board-expense-categories-detail",
            kwargs={"board_pk": str(board.id), "pk": str(global_category.id)},
        )
        response = self.client.delete(url)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(ExpenseCategory.objects.filter(id=global_category.id).exists())

    def test_update_expense_category(self):
        board = Board.objects.create(name="Test Board", created_by=self.user)
        BoardUser.objects.create(user=self.user, board=board)
        category = ExpenseCategory.objects.create(name="Groceries", emoji="🛒", board=board)
        url = reverse(
            "board-expense-categories-detail",
            kwargs={"board_pk": str(board.id), "pk": str(category.id)},
        )
        response = self.client.patch(url, {"name": "Food", "emoji": "🍔"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        category.refresh_from_db()
        self.assertEqual(category.name, "Food")
        self.assertEqual(category.emoji, "🍔")

    def test_update_in_use_expense_category(self):
        """In-use categories can still be renamed, just not deleted."""
        board = Board.objects.create(name="Test Board", created_by=self.user)
        BoardUser.objects.create(user=self.user, board=board)
        category = ExpenseCategory.objects.create(name="Groceries", emoji="🛒", board=board)
        Expense.objects.create(
            board=board,
            payer=self.user,
            amount=Decimal("10.00"),
            description="Milk",
            split_type="equal",
            category=category,
        )
        url = reverse(
            "board-expense-categories-detail",
            kwargs={"board_pk": str(board.id), "pk": str(category.id)},
        )
        response = self.client.patch(url, {"name": "Food"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        category.refresh_from_db()
        self.assertEqual(category.name, "Food")

    def test_cannot_update_global_expense_category(self):
        board = Board.objects.create(name="Test Board", created_by=self.user)
        BoardUser.objects.create(user=self.user, board=board)
        global_category = ExpenseCategory.objects.create(name="Other", emoji="💰", board=None)
        url = reverse(
            "board-expense-categories-detail",
            kwargs={"board_pk": str(board.id), "pk": str(global_category.id)},
        )
        response = self.client.patch(url, {"name": "Renamed"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        global_category.refresh_from_db()
        self.assertEqual(global_category.name, "Other")

    def test_cannot_move_expense_category_to_another_board_via_update(self):
        board = Board.objects.create(name="Test Board", created_by=self.user)
        BoardUser.objects.create(user=self.user, board=board)
        other_board = Board.objects.create(name="Other Board", created_by=self.user)
        category = ExpenseCategory.objects.create(name="Groceries", emoji="🛒", board=board)
        url = reverse(
            "board-expense-categories-detail",
            kwargs={"board_pk": str(board.id), "pk": str(category.id)},
        )
        response = self.client.patch(url, {"board": str(other_board.id)}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        category.refresh_from_db()
        self.assertEqual(category.board_id, board.id)

    def test_nested_board_expenses_list(self):
        """Test retrieving expenses for a specific board via nested route."""
        board = Board.objects.create(name="Test Board", created_by=self.user)
        BoardUser.objects.create(user=self.user, board=board)
        user2 = self.create_random_user()
        BoardUser.objects.create(user=user2, board=board)

        # Create a second board with different expenses
        board2 = Board.objects.create(
            name="Second Board", description="Another board", created_by=self.user
        )
        BoardUser.objects.create(user=self.user, board=board2)

        # Create expenses in the first board
        url_nested = reverse("board-expenses-list", kwargs={"board_pk": str(board.id)})
        expense1_data = {
            "payer_id": str(self.user.id),
            "board": str(board.id),
            "amount": 100.00,
            "description": "Board 1 Expense 1",
            "split_type": "equal",
        }
        response = self.client.post(url_nested, expense1_data, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        expense2_data = {
            "payer_id": str(user2.id),
            "board": str(board.id),
            "amount": 50.00,
            "description": "Board 1 Expense 2",
            "split_type": "equal",
        }
        response = self.client.post(url_nested, expense2_data, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        # Create an expense in the second board
        url_nested2 = reverse("board-expenses-list", kwargs={"board_pk": str(board2.id)})
        expense3_data = {
            "payer_id": str(self.user.id),
            "board": str(board2.id),
            "amount": 75.00,
            "description": "Board 2 Expense 1",
            "split_type": "equal",
        }
        response = self.client.post(url_nested2, expense3_data, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        # Test retrieving expenses for board 1
        response = self.client.get(url_nested)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        expenses = response.json()["results"]
        self.assertEqual(len(expenses), 2)
        descriptions = [e["description"] for e in expenses]
        self.assertIn("Board 1 Expense 1", descriptions)
        self.assertIn("Board 1 Expense 2", descriptions)
        self.assertNotIn("Board 2 Expense 1", descriptions)

        # Test retrieving expenses for board 2
        response = self.client.get(url_nested2)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        expenses = response.json()["results"]
        self.assertEqual(len(expenses), 1)
        self.assertEqual(expenses[0]["description"], "Board 2 Expense 1")

    def test_nested_board_expenses_detail(self):
        """Test retrieving a specific expense via nested route."""
        board = Board.objects.create(name="Test Board", created_by=self.user)
        BoardUser.objects.create(user=self.user, board=board)

        # Create an expense
        expense = Expense.objects.create(
            payer=self.user,
            board=board,
            amount=Decimal("200.00"),
            description="Detail Test Expense",
            split_type="equal",
        )
        ExpenseSplit.objects.create(expense=expense, user=self.user, share_amount=Decimal("200.00"))

        # Test retrieving via nested route
        url = reverse(
            "board-expenses-detail", kwargs={"board_pk": str(board.id), "id": str(expense.id)}
        )
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        expense_data = response.json()
        self.assertEqual(expense_data["description"], "Detail Test Expense")
        self.assertEqual(expense_data["amount"], 200.00)
        self.assertEqual(expense_data["board"], str(board.id))

    def test_nested_board_expenses_update(self):
        """Test updating an expense via nested route."""
        board = Board.objects.create(name="Test Board", created_by=self.user)
        BoardUser.objects.create(user=self.user, board=board)
        user2 = self.create_random_user()
        BoardUser.objects.create(user=user2, board=board)

        # Create an expense
        expense = Expense.objects.create(
            payer=self.user,
            board=board,
            amount=Decimal("150.00"),
            description="Update Test Expense",
            split_type="amount",
        )
        ExpenseSplit.objects.create(expense=expense, user=self.user, share_amount=Decimal("100.00"))
        ExpenseSplit.objects.create(expense=expense, user=user2, share_amount=Decimal("50.00"))

        # Update splits via nested route
        url = reverse(
            "board-expenses-detail", kwargs={"board_pk": str(board.id), "id": str(expense.id)}
        )
        update_data = {
            "splits": [
                {"user": str(self.user.id), "share_amount": 75.00},
                {"user": str(user2.id), "share_amount": 75.00},
            ]
        }
        response = self.client.patch(url, update_data, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, f"Error: {response.content}")
        updated_expense = response.json()
        self.assertEqual(
            sorted([Decimal(s["share_amount"]) for s in updated_expense["splits"]]),
            [Decimal("75.00"), Decimal("75.00")],
        )

    def test_nested_board_expenses_permission(self):
        """Test that users can't access expenses from boards they're not members of."""
        # Create another user with their own board
        other_user = self.create_random_user()
        other_board = Board.objects.create(
            name="Other User Board", description="Not accessible", created_by=other_user
        )
        BoardUser.objects.create(user=other_user, board=other_board)

        # Create an expense in the other user's board
        other_expense = Expense.objects.create(
            payer=other_user,
            board=other_board,
            amount=Decimal("100.00"),
            description="Private Expense",
            split_type="equal",
        )
        ExpenseSplit.objects.create(
            expense=other_expense, user=other_user, share_amount=Decimal("100.00")
        )

        # Try to access via nested route - should be forbidden
        url = reverse("board-expenses-list", kwargs={"board_pk": str(other_board.id)})
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_expense_stats(self):
        """Stats endpoint returns correct totals by user and by category."""
        board = Board.objects.create(name="Stats Board", created_by=self.user)
        BoardUser.objects.create(user=self.user, board=board)
        user2 = self.create_random_user()
        BoardUser.objects.create(user=user2, board=board)

        groceries = ExpenseCategory.objects.create(name="Groceries", emoji="🛒", board=board)
        rent = ExpenseCategory.objects.create(name="Rent", emoji="🏠", board=board)

        create_url = reverse("board-expenses-list", kwargs={"board_pk": str(board.id)})
        self.client.post(
            create_url,
            {
                "payer_id": str(self.user.id),
                "amount": "100.00",
                "description": "Groceries run",
                "split_type": "equal",
                "category_id": str(groceries.id),
            },
            format="json",
        )
        self.client.post(
            create_url,
            {
                "payer_id": str(user2.id),
                "amount": "50.00",
                "description": "More groceries",
                "split_type": "equal",
                "category_id": str(groceries.id),
            },
            format="json",
        )
        self.client.post(
            create_url,
            {
                "payer_id": str(self.user.id),
                "amount": "200.00",
                "description": "Rent",
                "split_type": "equal",
                "category_id": str(rent.id),
            },
            format="json",
        )
        self.client.post(
            create_url,
            {
                "payer_id": str(self.user.id),
                "amount": "10.00",
                "description": "Misc, no category",
                "split_type": "equal",
            },
            format="json",
        )

        url = reverse("board-expenses-stats", kwargs={"board_pk": str(board.id)})
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        data = response.json()

        self.assertEqual(Decimal(data["total"]), Decimal("360.00"))

        by_user = {row["user"]["id"]: Decimal(row["total"]) for row in data["by_user"]}
        self.assertEqual(by_user[str(self.user.id)], Decimal("310.00"))
        self.assertEqual(by_user[str(user2.id)], Decimal("50.00"))

        by_category = {
            row["category"]["id"] if row["category"] else None: Decimal(row["total"])
            for row in data["by_category"]
        }
        self.assertEqual(by_category[str(groceries.id)], Decimal("150.00"))
        self.assertEqual(by_category[str(rent.id)], Decimal("200.00"))
        self.assertEqual(by_category[None], Decimal("10.00"))

        # Equal splits between the two board members on every expense: each
        # owes half of the 360.00 total (180.00), regardless of who paid.
        balances = {row["user"]["id"]: Decimal(row["balance"]) for row in data["balances"]}
        self.assertEqual(balances[str(self.user.id)], Decimal("130.00"))
        self.assertEqual(balances[str(user2.id)], Decimal("-130.00"))

    def test_expense_stats_permission(self):
        """Users who aren't board members can't fetch its stats."""
        other_user = self.create_random_user()
        other_board = Board.objects.create(name="Other Board", created_by=other_user)
        BoardUser.objects.create(user=other_user, board=other_board)

        url = reverse("board-expenses-stats", kwargs={"board_pk": str(other_board.id)})
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_expense_stats_empty_board(self):
        """A board with no expenses returns zeroed-out stats, not an error."""
        board = Board.objects.create(name="Empty Board", created_by=self.user)
        BoardUser.objects.create(user=self.user, board=board)

        url = reverse("board-expenses-stats", kwargs={"board_pk": str(board.id)})
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        data = response.json()
        self.assertEqual(Decimal(data["total"]), Decimal("0"))
        self.assertEqual(data["by_user"], [])
        self.assertEqual(data["by_category"], [])
        self.assertEqual(data["balances"], [])

    def test_leave_board_with_other_members(self):
        """A user can leave a board as long as another member remains."""
        board = Board.objects.create(name="Shared Board", created_by=self.user)
        BoardUser.objects.create(user=self.user, board=board)
        user2 = self.create_random_user()
        BoardUser.objects.create(user=user2, board=board)

        url = reverse("board-leave", args=[str(board.id)])
        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(BoardUser.objects.filter(board=board, user=self.user).exists())
        self.assertTrue(BoardUser.objects.filter(board=board, user=user2).exists())

    def test_cannot_leave_board_as_sole_member(self):
        """A user can't leave a board they're the only member of."""
        board = Board.objects.create(name="Solo Board", created_by=self.user)
        BoardUser.objects.create(user=self.user, board=board)

        url = reverse("board-leave", args=[str(board.id)])
        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertTrue(BoardUser.objects.filter(board=board, user=self.user).exists())

    def test_remove_user_from_board(self):
        """A board member can remove another member from the board."""
        board = Board.objects.create(name="Shared Board", created_by=self.user)
        BoardUser.objects.create(user=self.user, board=board)
        user2 = self.create_random_user()
        BoardUser.objects.create(user=user2, board=board)

        url = reverse("board-remove-user", args=[str(board.id)])
        response = self.client.post(url, {"user_id": str(user2.id)}, format="json")
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(BoardUser.objects.filter(board=board, user=user2).exists())
        self.assertTrue(BoardUser.objects.filter(board=board, user=self.user).exists())

    def test_cannot_remove_last_user_from_board(self):
        """Removing the only remaining member should fail; delete the board instead."""
        board = Board.objects.create(name="Solo Board", created_by=self.user)
        BoardUser.objects.create(user=self.user, board=board)

        url = reverse("board-remove-user", args=[str(board.id)])
        response = self.client.post(url, {"user_id": str(self.user.id)}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertTrue(BoardUser.objects.filter(board=board, user=self.user).exists())

    def test_remove_user_not_on_board(self):
        """Attempting to remove a user who isn't a member returns 404."""
        board = Board.objects.create(name="Shared Board", created_by=self.user)
        BoardUser.objects.create(user=self.user, board=board)
        user2 = self.create_random_user()
        BoardUser.objects.create(user=user2, board=board)
        other_user = self.create_random_user()

        url = reverse("board-remove-user", args=[str(board.id)])
        response = self.client.post(url, {"user_id": str(other_user.id)}, format="json")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_delete_only_board(self):
        """Deleting a user's only board should succeed and cascade to its expenses."""
        board = Board.objects.create(name="Solo Board", created_by=self.user)
        BoardUser.objects.create(user=self.user, board=board)
        expense = Expense.objects.create(
            payer=self.user,
            board=board,
            amount=Decimal("10.00"),
            description="Soon deleted",
            split_type="equal",
        )
        ExpenseSplit.objects.create(expense=expense, user=self.user, share_amount=Decimal("10.00"))

        url = reverse("board-detail", args=[str(board.id)])
        response = self.client.delete(url)
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(Board.objects.filter(id=board.id).exists())
        self.assertFalse(Expense.objects.filter(board_id=board.id).exists())

        response = self.client.get(reverse("board-list"))
        self.assertEqual(response.json()["results"], [])


class PushNotificationTests(APITestCase):
    """Tests for push token registration and notification preferences."""

    def create_random_user(self):
        uuid = uuid4().__str__()
        return User.objects.create_user(
            username=uuid,
            email=f"{uuid}@example.com",
            password="testpassword123",
        )

    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            username="pushuser", email="push@example.com", password="pushpassword123"
        )
        self.client.force_authenticate(user=self.user)

    def test_register_push_token(self):
        url = reverse("push-token-list")
        response = self.client.post(
            url, {"token": "ExponentPushToken[abc123]"}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(PushToken.objects.filter(user=self.user).count(), 1)

    def test_registering_same_token_twice_upserts(self):
        url = reverse("push-token-list")
        self.client.post(url, {"token": "ExponentPushToken[dup]"}, format="json")
        self.client.post(url, {"token": "ExponentPushToken[dup]"}, format="json")
        self.assertEqual(PushToken.objects.filter(token="ExponentPushToken[dup]").count(), 1)

    def test_re_registering_token_reassigns_owner(self):
        """A token re-registered under a different account (device reinstall,
        different user logging in) should move to the new owner."""
        url = reverse("push-token-list")
        self.client.post(url, {"token": "ExponentPushToken[shared]"}, format="json")

        other_user = self.create_random_user()
        other_client = APIClient()
        other_client.force_authenticate(user=other_user)
        other_client.post(url, {"token": "ExponentPushToken[shared]"}, format="json")

        token = PushToken.objects.get(token="ExponentPushToken[shared]")
        self.assertEqual(token.user, other_user)

    def test_delete_push_token(self):
        token = PushToken.objects.create(user=self.user, token="ExponentPushToken[todelete]")
        url = reverse("push-token-detail", args=[str(token.id)])
        response = self.client.delete(url)
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(PushToken.objects.filter(id=token.id).exists())

    def test_cannot_delete_another_users_push_token(self):
        other_user = self.create_random_user()
        token = PushToken.objects.create(user=other_user, token="ExponentPushToken[notyours]")
        url = reverse("push-token-detail", args=[str(token.id)])
        response = self.client.delete(url)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_app_wide_toggle_defaults_true_and_is_patchable(self):
        self.assertTrue(self.user.push_notifications_enabled)
        url = reverse("user-detail", args=[str(self.user.id)])
        response = self.client.patch(url, {"push_notifications_enabled": False}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.user.refresh_from_db()
        self.assertFalse(self.user.push_notifications_enabled)

    def test_board_notification_toggle(self):
        board = Board.objects.create(name="Push Board", created_by=self.user)
        board_user = BoardUser.objects.create(user=self.user, board=board)
        self.assertTrue(board_user.notify_on_expense)

        url = reverse("board-notifications", args=[str(board.id)])
        response = self.client.patch(url, {"notify_on_expense": False}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(response.json()["notify_on_expense"])
        board_user.refresh_from_db()
        self.assertFalse(board_user.notify_on_expense)

    def test_board_notification_toggle_requires_boolean(self):
        board = Board.objects.create(name="Push Board", created_by=self.user)
        BoardUser.objects.create(user=self.user, board=board)
        url = reverse("board-notifications", args=[str(board.id)])
        response = self.client.patch(url, {"notify_on_expense": "not-a-bool"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_notify_expense_added_excludes_payer_and_opted_out_users(self):
        """Only board members other than the payer, with both the per-board
        and app-wide toggles on, and a registered token, should be notified."""
        from unittest.mock import patch as mock_patch

        from habits.notifications import notify_expense_added

        board = Board.objects.create(name="Notif Board", created_by=self.user)
        BoardUser.objects.create(user=self.user, board=board)

        opted_in = self.create_random_user()
        BoardUser.objects.create(user=opted_in, board=board)
        PushToken.objects.create(user=opted_in, token="ExponentPushToken[optedin]")

        opted_out_per_board = self.create_random_user()
        BoardUser.objects.create(user=opted_out_per_board, board=board, notify_on_expense=False)
        PushToken.objects.create(user=opted_out_per_board, token="ExponentPushToken[perboard]")

        opted_out_app_wide = self.create_random_user()
        opted_out_app_wide.push_notifications_enabled = False
        opted_out_app_wide.save(update_fields=["push_notifications_enabled"])
        BoardUser.objects.create(user=opted_out_app_wide, board=board)
        PushToken.objects.create(user=opted_out_app_wide, token="ExponentPushToken[appwide]")

        no_token_user = self.create_random_user()
        BoardUser.objects.create(user=no_token_user, board=board)

        expense = Expense.objects.create(
            payer=self.user,
            board=board,
            amount=Decimal("10.00"),
            description="Notif test",
            split_type="equal",
        )

        with mock_patch("habits.notifications._executor.submit") as mock_submit:
            notify_expense_added(expense)

        self.assertEqual(mock_submit.call_count, 1)
        messages = mock_submit.call_args.args[1]
        tokens_notified = {m["to"] for m in messages}
        self.assertEqual(tokens_notified, {"ExponentPushToken[optedin]"})

    def test_notify_expense_added_sends_nothing_when_no_recipients(self):
        from unittest.mock import patch as mock_patch

        from habits.notifications import notify_expense_added

        board = Board.objects.create(name="Solo Notif Board", created_by=self.user)
        BoardUser.objects.create(user=self.user, board=board)
        expense = Expense.objects.create(
            payer=self.user,
            board=board,
            amount=Decimal("5.00"),
            description="Solo",
            split_type="equal",
        )

        with mock_patch("habits.notifications._executor.submit") as mock_submit:
            notify_expense_added(expense)

        mock_submit.assert_not_called()


# Realtime websocket nudges.
#
# These use TransactionTestCase rather than TestCase because broadcasts are
# deferred with transaction.on_commit, which never fires inside the transaction
# TestCase wraps each test in - the nudges would silently never be sent.
#
# The channel layer here is the in-memory one (no REDIS_URL in tests). That
# covers routing, auth, group membership and fan-out; what it cannot cover is
# delivery *between* worker processes, which is the one thing Redis exists for.


def _ws(token_key):
    return WebsocketCommunicator(application, f"/ws/boards/?token={token_key}")


class RealtimeConsumerTests(TransactionTestCase):
    """Who receives nudges over the websocket, and who is refused a socket."""

    def setUp(self):
        self.alice = User.objects.create_user(username="alice", password="pw")
        self.bob = User.objects.create_user(username="bob", password="pw")
        self.alice_token = Token.objects.create(user=self.alice)
        self.bob_token = Token.objects.create(user=self.bob)
        self.board = Board.objects.create(name="Home", created_by=self.alice)
        BoardUser.objects.create(board=self.board, user=self.alice)

    async def _add_expense(self, amount="10.00"):
        return await sync_to_async(Expense.objects.create)(
            board=self.board, payer=self.alice, amount=amount, description="coffee"
        )

    async def test_member_receives_expense_nudge(self):
        comm = _ws(self.alice_token.key)
        connected, _ = await comm.connect()
        assert connected

        await self._add_expense()

        message = await comm.receive_json_from(timeout=5)
        assert message["type"] == "board.changed"
        assert message["board_id"] == str(self.board.id)
        assert message["kind"] == "expense"
        await comm.disconnect()

    async def test_non_member_receives_nothing(self):
        """A socket must only see boards its user actually belongs to."""
        comm = _ws(self.bob_token.key)
        connected, _ = await comm.connect()
        assert connected

        await self._add_expense()

        assert await comm.receive_nothing(timeout=1)
        await comm.disconnect()

    async def test_invalid_token_is_refused(self):
        comm = _ws("not-a-real-token")
        connected, code = await comm.connect()
        assert not connected
        assert code == 4001

    async def test_missing_token_is_refused(self):
        comm = WebsocketCommunicator(application, "/ws/boards/")
        connected, code = await comm.connect()
        assert not connected
        assert code == 4001

    async def test_ping_is_answered(self):
        """The client heartbeat: without a reply it assumes a dead link."""
        comm = _ws(self.alice_token.key)
        await comm.connect()
        await comm.send_json_to({"action": "ping"})
        assert (await comm.receive_json_from(timeout=5))["type"] == "pong"
        await comm.disconnect()

    async def test_joining_a_board_subscribes_an_open_socket(self):
        """Being added to a board must go live without needing a reconnect."""
        comm = _ws(self.bob_token.key)
        await comm.connect()

        await sync_to_async(BoardUser.objects.create)(board=self.board, user=self.bob)
        # The membership refresh reaches Bob's per-user group and makes the
        # consumer re-resolve which board groups it belongs to.
        assert (await comm.receive_json_from(timeout=5))["kind"] == "members"

        await self._add_expense(amount="4.00")
        message = await comm.receive_json_from(timeout=5)
        assert message["board_id"] == str(self.board.id)
        assert message["kind"] == "expense"
        await comm.disconnect()


class RealtimeFailOpenTests(TransactionTestCase):
    """A degraded channel layer must never affect the REST API."""

    def setUp(self):
        self.user = User.objects.create_user(username="carol", password="pw")
        self.board = Board.objects.create(name="Flat", created_by=self.user)
        BoardUser.objects.create(board=self.board, user=self.user)

    def test_write_succeeds_when_channel_layer_is_unavailable(self):
        """The one that matters: broadcasts run in an on_commit hook, so an
        exception there would surface as a 500 on an *already committed* write -
        the user retries and duplicates the expense."""
        # The logger is patched rather than left to run: Sentry's logging
        # integration would otherwise ship these deliberate failures to the real
        # project on every test run. Asserting on it also pins down that the
        # failure is *logged* and not silently swallowed.
        with mock.patch.object(realtime.logger, "exception") as logged:
            with mock.patch(
                "habits.realtime.get_channel_layer",
                side_effect=ConnectionError("redis is down"),
            ):
                expense = Expense.objects.create(
                    board=self.board, payer=self.user, amount=Decimal("5.00")
                )
        assert Expense.objects.filter(pk=expense.pk).exists()
        assert logged.called, "a failed broadcast must still be logged"

    def test_global_category_does_not_broadcast(self):
        """Seeded default categories belong to no board and so have nobody to
        notify; broadcasting them would be a send to a group that can't exist."""
        with mock.patch("habits.realtime._send") as send:
            ExpenseCategory.objects.create(name="Global", emoji="🌍", board=None)
        send.assert_not_called()

    def test_board_category_does_broadcast(self):
        with mock.patch("habits.realtime._send") as send:
            ExpenseCategory.objects.create(name="Food", emoji="🍕", board=self.board)
        assert send.called

    def test_realtime_disabled_skips_broadcasts(self):
        """The production kill switch."""
        with mock.patch("habits.realtime._send") as send:
            with self.settings(REALTIME_ENABLED=False):
                Expense.objects.create(board=self.board, payer=self.user, amount=Decimal("3.00"))
        send.assert_not_called()


class ProfilePictureTests(APITestCase):
    def setUp(self):
        media_root = tempfile.TemporaryDirectory()
        self.addCleanup(media_root.cleanup)
        media_settings = override_settings(MEDIA_ROOT=media_root.name)
        media_settings.enable()
        self.addCleanup(media_settings.disable)

        self.url = reverse("user-set-profile-picture")
        self.user = User.objects.create_user(username="pic", email="pic@example.com", password="pw123456789")
        self.client.force_authenticate(user=self.user)

    def make_image(self, name="photo.jpg", size=(2000, 1000), fmt="JPEG", exif=None):
        buf = io.BytesIO()
        Image.new("RGB", size, "red").save(buf, fmt, **({"exif": exif} if exif else {}))
        return SimpleUploadedFile(name, buf.getvalue())

    def gps_exif(self):
        exif = Image.Exif()
        exif[0x0110] = "Test Camera"
        exif.get_ifd(0x8825)[2] = (51.0, 30.0, 0.0)  # GPSLatitude
        exif[0x0112] = 6  # Orientation: rotate 90 CW to display
        return exif

    def upload(self, file):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(self.url, {"profile_picture": file}, format="multipart")

    def stored(self):
        self.user.refresh_from_db()
        return self.user.profile_picture

    def test_upload_is_resized_stripped_and_renamed(self):
        response = self.upload(self.make_image(exif=self.gps_exif()))
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        picture = self.stored()
        self.assertRegex(picture.name, r"^profile_pictures/[0-9a-f]{32}\.jpg$")
        with Image.open(picture.path) as im:
            self.assertEqual(im.format, "JPEG")
            # 2000x1000 rotated by its EXIF orientation, then fit into 512.
            self.assertEqual(im.size, (256, 512))
            self.assertEqual(len(im.getexif()), 0)

    def test_transparent_png_is_accepted(self):
        buf = io.BytesIO()
        Image.new("RGBA", (10, 10), (0, 0, 0, 0)).save(buf, "PNG")
        response = self.upload(SimpleUploadedFile("a.png", buf.getvalue()))
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_non_image_is_rejected(self):
        response = self.upload(SimpleUploadedFile("x.html", b"<script>alert(1)</script>"))
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(self.stored())

    def test_replacing_deletes_old_file(self):
        self.upload(self.make_image())
        old = self.stored()
        self.assertTrue(old.storage.exists(old.name))

        self.upload(self.make_image())
        self.assertFalse(old.storage.exists(old.name))
        self.assertTrue(old.storage.exists(self.stored().name))

    def test_failed_replacement_keeps_old_file(self):
        self.upload(self.make_image())
        old = self.stored()
        self.upload(SimpleUploadedFile("x.txt", b"nope"))
        self.assertEqual(self.stored().name, old.name)
        self.assertTrue(old.storage.exists(old.name))

    def test_deleting_account_deletes_file(self):
        self.upload(self.make_image())
        picture = self.stored()
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.delete(reverse("user-detail", args=[self.user.pk]))
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(picture.storage.exists(picture.name))

    def test_clean_command(self):
        from django.core.files.storage import default_storage
        from django.core.management import call_command

        legacy = default_storage.save("profile_pictures/legacy.jpg", self.make_image(exif=self.gps_exif()))
        bogus = default_storage.save("profile_pictures/evil.html", io.BytesIO(b"<script></script>"))
        orphan = default_storage.save("profile_pictures/orphan.jpg", self.make_image())
        User.objects.filter(pk=self.user.pk).update(profile_picture=legacy)
        bogus_user = User.objects.create_user(username="b", email="b@example.com", password="pw123456789")
        User.objects.filter(pk=bogus_user.pk).update(profile_picture=bogus)
        gone_user = User.objects.create_user(username="g", email="g@example.com", password="pw123456789")
        User.objects.filter(pk=gone_user.pk).update(profile_picture="profile_pictures/gone.jpg")

        call_command("clean_profile_pictures", "--dry-run", stdout=io.StringIO())
        self.assertTrue(default_storage.exists(orphan))
        self.assertEqual(self.stored().name, legacy)

        call_command("clean_profile_pictures", stdout=io.StringIO())
        self.assertRegex(self.stored().name, r"^profile_pictures/[0-9a-f]{32}\.jpg$")
        with Image.open(self.stored().path) as im:
            self.assertEqual(len(im.getexif()), 0)
        for name in (legacy, bogus, orphan):
            self.assertFalse(default_storage.exists(name), name)
        bogus_user.refresh_from_db()
        gone_user.refresh_from_db()
        self.assertFalse(bogus_user.profile_picture)
        self.assertFalse(gone_user.profile_picture)
        self.assertEqual(default_storage.listdir("profile_pictures")[1], [self.stored().name.split("/")[1]])


class ExpenseSplitIntegrityTests(APITestCase):
    """Splits must always cover their expense exactly, or board balances stop
    summing to zero. This broke in production when edits were cut off halfway
    between deleting an expense's splits and recreating them."""

    def setUp(self):
        self.users = [
            User.objects.create_user(username=f"member{i}", email=f"member{i}@example.com", password="pw123456789")
            for i in range(4)
        ]
        self.board = Board.objects.create(name="Flat", created_by=self.users[0])
        for user in self.users:
            BoardUser.objects.create(board=self.board, user=user)
        self.client.force_authenticate(user=self.users[0])

    def payload(self, amount, payer, people, split_type="equal", **extra):
        return {
            "amount": amount,
            "description": "Dinner",
            "category_id": None,
            "date": "2026-11-26",
            "split_type": split_type,
            "payer_id": str(payer.id),
            "splits": [{"user": str(u.id)} for u in people],
            **extra,
        }

    def create(self, *args, **kwargs):
        url = reverse("board-expenses-list", kwargs={"board_pk": str(self.board.id)})
        response = self.client.post(url, self.payload(*args, **kwargs), format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.content)
        return response.json()["id"]

    def put(self, expense_id, *args, **kwargs):
        # The app edits through the top-level route, not the nested one.
        return self.client.put(f"/api/expenses/{expense_id}/", self.payload(*args, **kwargs), format="json")

    def splits(self, expense_id):
        return dict(ExpenseSplit.objects.filter(expense_id=expense_id).values_list("user__username", "share_amount"))

    def test_balances_sum_to_zero(self):
        a, b, c, d = self.users
        self.create("11.60", a, self.users)
        self.create("35.10", b, [a, b, c])
        self.create("10.00", c, [a, d])
        edited = self.create("36.00", d, self.users)
        self.assertEqual(self.put(edited, "37.33", d, [b, c, d]).status_code, status.HTTP_200_OK)
        percentage = {
            "splits": [
                {"user": str(a.id), "percentage": "33.33"},
                {"user": str(b.id), "percentage": "33.33"},
                {"user": str(c.id), "percentage": "33.34"},
            ]
        }
        self.create("284.20", a, [], split_type="percentage", **percentage)

        url = reverse("board-expenses-stats", kwargs={"board_pk": str(self.board.id)})
        stats = self.client.get(url).json()
        self.assertEqual(sum(Decimal(str(row["balance"])) for row in stats["balances"]), Decimal("0"))
        self.assertEqual(
            sum(Decimal(str(row["total"])) for row in stats["by_user"]), Decimal(str(stats["total"]))
        )

    def test_failed_edit_keeps_existing_splits(self):
        """The edit deletes every split before validating the new ones, so a
        rejected edit must roll the delete back too."""
        expense_id = self.create("11.60", self.users[0], self.users)
        before = self.splits(expense_id)

        a = self.users[0]
        response = self.put(expense_id, "11.60", a, [a, a])  # duplicate member
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.splits(expense_id), before)
        self.assertEqual(sum(before.values()), Decimal("11.60"))

    def patch(self, expense_id, data):
        return self.client.patch(f"/api/expenses/{expense_id}/", data, format="json")

    def test_patching_amount_rebuilds_equal_splits(self):
        a, b, c, d = self.users
        expense_id = self.create("30.00", a, [a, b, c])
        self.assertEqual(self.patch(expense_id, {"amount": "45.00"}).status_code, status.HTTP_200_OK)
        # Same three people, new shares; d stays out.
        self.assertEqual(
            self.splits(expense_id),
            {"member0": Decimal("15.00"), "member1": Decimal("15.00"), "member2": Decimal("15.00")},
        )

    def test_patching_amount_keeps_percentages(self):
        a, b, _, _ = self.users
        splits = {"splits": [{"user": str(a.id), "percentage": "25"}, {"user": str(b.id), "percentage": "75"}]}
        expense_id = self.create("100.00", a, [], split_type="percentage", **splits)
        self.assertEqual(self.patch(expense_id, {"amount": "200.00"}).status_code, status.HTTP_200_OK)
        self.assertEqual(self.splits(expense_id), {"member0": Decimal("50.00"), "member1": Decimal("150.00")})

    def test_patching_amount_of_amount_split_needs_splits(self):
        a, b, _, _ = self.users
        splits = {"splits": [{"user": str(a.id), "share_amount": "4.00"}, {"user": str(b.id), "share_amount": "6.00"}]}
        expense_id = self.create("10.00", a, [], split_type="amount", **splits)
        response = self.patch(expense_id, {"amount": "20.00"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        # Rolled back: amount and shares as they were.
        self.assertEqual(Expense.objects.get(pk=expense_id).amount, Decimal("10.00"))
        self.assertEqual(self.splits(expense_id), {"member0": Decimal("4.00"), "member1": Decimal("6.00")})

    def test_patching_split_type_to_equal_keeps_people(self):
        a, b, _, _ = self.users
        splits = {"splits": [{"user": str(a.id), "share_amount": "4.00"}, {"user": str(b.id), "share_amount": "6.00"}]}
        expense_id = self.create("10.00", a, [], split_type="amount", **splits)
        self.assertEqual(self.patch(expense_id, {"split_type": "equal"}).status_code, status.HTTP_200_OK)
        self.assertEqual(self.splits(expense_id), {"member0": Decimal("5.00"), "member1": Decimal("5.00")})

    def test_patching_description_leaves_splits_alone(self):
        a, b, _, _ = self.users
        splits = {"splits": [{"user": str(a.id), "share_amount": "4.00"}, {"user": str(b.id), "share_amount": "6.00"}]}
        expense_id = self.create("10.00", a, [], split_type="amount", **splits)
        self.assertEqual(self.patch(expense_id, {"description": "Renamed"}).status_code, status.HTTP_200_OK)
        self.assertEqual(self.splits(expense_id), {"member0": Decimal("4.00"), "member1": Decimal("6.00")})

    def test_deleting_a_payer_is_refused(self):
        """Even when they aren't in the split themselves."""
        from django.db.models import ProtectedError

        a, b, c, _ = self.users
        self.create("12.00", b, [a, c])
        with self.assertRaises(ProtectedError):
            b.delete()

    def test_deleting_a_user_with_splits_is_refused(self):
        """Cascading would delete their shares and leave other members'
        expenses short."""
        from django.db.models import ProtectedError

        self.create("12.00", self.users[0], self.users)
        with self.assertRaises(ProtectedError):
            self.users[1].delete()


class ExpenseBroadcastTests(TransactionTestCase):
    """Real commits, because the point is what reaches on_commit."""

    def setUp(self):
        self.users = [
            User.objects.create_user(username=f"bc{i}", email=f"bc{i}@example.com", password="pw123456789")
            for i in range(4)
        ]
        self.board = Board.objects.create(name="Flat", created_by=self.users[0])
        for user in self.users:
            BoardUser.objects.create(board=self.board, user=user)
        self.client = APIClient()
        self.client.force_authenticate(user=self.users[0])

    def test_edit_broadcasts_once(self):
        """An edit saves the expense and deletes and recreates every split.
        Each of those used to send its own broadcast, inline, which with Redis
        down meant seconds per row."""
        payload = {
            "amount": "11.60",
            "description": "Dinner",
            "split_type": "equal",
            "payer_id": str(self.users[0].id),
            "splits": [{"user": str(u.id)} for u in self.users],
        }
        url = reverse("board-expenses-list", kwargs={"board_pk": str(self.board.id)})
        expense_id = self.client.post(url, payload, format="json").json()["id"]

        with mock.patch("habits.realtime.broadcast_board_changed") as broadcast:
            response = self.client.put(f"/api/expenses/{expense_id}/", payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        broadcast.assert_called_once_with(self.board.id, "expense")



# The admin renders static tags, and the manifest storage used in production
# only has entries after collectstatic.
@override_settings(
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }
)
class DeleteAccountTests(APITestCase):
    """Expenses and splits PROTECT their users, so deleting an account that took
    part in expenses anonymises it instead of failing."""

    def setUp(self):
        self.alice = User.objects.create_user(
            username="alice", email="alice@example.com", password="pw123456789", first_name="Alice"
        )
        self.bob = User.objects.create_user(username="bob", email="bob@example.com", password="pw123456789")
        self.board = Board.objects.create(name="Flat", created_by=self.alice)
        for user in (self.alice, self.bob):
            BoardUser.objects.create(board=self.board, user=user)

    def delete_account(self, user):
        self.client.force_authenticate(user=user)
        response = self.client.delete(f"/api/users/{user.id}/")
        self.client.force_authenticate(user=None)
        return response

    def add_expense(self):
        self.client.force_authenticate(user=self.alice)
        url = reverse("board-expenses-list", kwargs={"board_pk": str(self.board.id)})
        response = self.client.post(
            url,
            {"amount": "10.00", "description": "Pizza", "split_type": "equal", "payer_id": str(self.alice.id)},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.client.force_authenticate(user=None)

    def test_user_without_expenses_is_deleted(self):
        self.assertEqual(self.delete_account(self.alice).status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(User.objects.filter(pk=self.alice.pk).exists())

    def test_user_with_expenses_is_anonymised(self):
        self.add_expense()
        Token.objects.create(user=self.alice)
        PushToken.objects.create(user=self.alice, token="ExponentPushToken[alice]")

        self.assertEqual(self.delete_account(self.alice).status_code, status.HTTP_204_NO_CONTENT)

        alice = User.objects.get(pk=self.alice.pk)
        self.assertEqual(alice.username, f"deleted-{alice.id.hex}")
        self.assertEqual((alice.email, alice.first_name, alice.last_name), ("", "", ""))
        self.assertFalse(alice.is_active)
        self.assertFalse(alice.has_usable_password())
        self.assertFalse(Token.objects.filter(user=alice).exists())
        self.assertFalse(PushToken.objects.filter(user=alice).exists())
        self.assertFalse(BoardUser.objects.filter(user=alice).exists())

        # Bob's view of the board is unchanged: the expense is still there and
        # the balances still add up.
        self.client.force_authenticate(user=self.bob)
        url = reverse("board-expenses-stats", kwargs={"board_pk": str(self.board.id)})
        stats = self.client.get(url).json()
        self.assertEqual(Decimal(str(stats["total"])), Decimal("10.00"))
        self.assertEqual(sum(Decimal(str(row["balance"])) for row in stats["balances"]), Decimal("0"))

        # And the old credentials no longer work.
        self.client.force_authenticate(user=None)
        response = self.client.post(
            "/api/auth/login/", {"username": "alice", "password": "pw123456789"}, format="json"
        )
        self.assertNotEqual(response.status_code, status.HTTP_200_OK)

    def test_admin_delete_anonymises(self):
        self.add_expense()
        carol = User.objects.create_user(username="carol", email="carol@example.com", password="pw123456789")
        root = User.objects.create_superuser(username="root", email="root@example.com", password="pw123456789")
        self.client.force_login(root)

        # The single delete page must not refuse a user with expenses.
        url = reverse("admin:habits_user_delete", args=[self.alice.pk])
        page = self.client.get(url)
        self.assertEqual(page.status_code, status.HTTP_200_OK)
        self.assertNotContains(page, "protected")
        self.assertEqual(self.client.post(url, {"post": "yes"}).status_code, status.HTTP_302_FOUND)
        self.assertFalse(User.objects.get(pk=self.alice.pk).is_active)  # in an expense: anonymised

        # Bulk delete from the list.
        response = self.client.post(
            reverse("admin:habits_user_changelist"),
            {"action": "delete_selected", "_selected_action": [str(carol.pk)], "post": "yes"},
        )
        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        self.assertFalse(User.objects.filter(pk=carol.pk).exists())  # never was: deleted

    def test_admin_change_page_renders(self):
        """Django 5.1 crashed rendering this on Python 3.14."""
        root = User.objects.create_superuser(username="root", email="root@example.com", password="pw123456789")
        self.client.force_login(root)
        response = self.client.get(reverse("admin:habits_user_change", args=[self.alice.pk]))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
