from django.contrib import admin
from . import models


class BoardUserInline(admin.TabularInline):
    model = models.BoardUser
    extra = 1
    fk_name = "user"


class ExpenseSplitInline(admin.TabularInline):
    model = models.ExpenseSplit
    extra = 1
    fk_name = "expense"


class ExpenseCategoryInline(admin.TabularInline):
    model = models.ExpenseCategory
    extra = 1
    fk_name = "board"


class BoardUserBoardInline(admin.TabularInline):
    model = models.BoardUser
    extra = 1
    fk_name = "board"


class UserModelAdmin(admin.ModelAdmin):
    list_display = (
        "username",
        "email",
        "email_verified",
        "is_active",
        "is_staff",
        "is_superuser",
        "date_joined",
    )
    list_filter = ("is_active", "is_staff", "is_superuser", "email_verified", "date_joined")
    search_fields = ("username", "email")
    ordering = ("-date_joined",)
    inlines = [BoardUserInline]

    # Deleting goes through User.delete_account, like the app's button:
    # users who took part in expenses are anonymised rather than deleted,
    # since their expenses and splits protect the row.
    def get_deleted_objects(self, objs, request):
        deleted, model_count, perms_needed, _protected = super().get_deleted_objects(objs, request)
        return deleted, model_count, perms_needed, []

    def delete_model(self, request, obj):
        obj.delete_account()

    def delete_queryset(self, request, queryset):
        for user in queryset:
            user.delete_account()


class BoardModelAdmin(admin.ModelAdmin):
    list_display = ("id", "name", "description", "created_by", "created_at", "updated_at")
    list_filter = ("created_by", "created_at", "updated_at")
    search_fields = ("name", "description")
    ordering = ("-created_at",)
    inlines = [BoardUserBoardInline, ExpenseCategoryInline]


class BoardUserModelAdmin(admin.ModelAdmin):
    list_display = ("id", "user", "board", "joined_at")
    list_filter = ("joined_at", "board")
    search_fields = ("user__username", "board__name")
    ordering = ("-joined_at",)


class HabitModelAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "board",
        "name",
        "description",
        "frequency",
        "is_active",
        "created_at",
        "updated_at",
    )
    list_filter = ("board", "frequency", "is_active", "created_at", "updated_at")
    search_fields = ("name", "description")
    ordering = ("-created_at",)


class ExpenseModelAdmin(admin.ModelAdmin):
    list_display = ("id", "payer", "created_by", "amount", "description", "created_at", "category")
    list_filter = ("payer", "created_by", "created_at")
    search_fields = ("description",)
    ordering = ("-created_at",)
    inlines = [ExpenseSplitInline]


class ExpenseCategoryModelAdmin(admin.ModelAdmin):
    list_display = ("id", "name", "emoji", "board")
    list_filter = ("board",)
    search_fields = ("name",)
    ordering = ("name",)


class PushTokenModelAdmin(admin.ModelAdmin):
    list_display = ("id", "user", "token", "created_at", "last_seen_at")
    list_filter = ("created_at",)
    search_fields = ("user__username", "token")
    ordering = ("-last_seen_at",)


class EmailVerificationTokenModelAdmin(admin.ModelAdmin):
    list_display = ("id", "user", "created_at", "expires_at")
    search_fields = ("user__username", "user__email")
    ordering = ("-created_at",)


class PasswordResetTokenModelAdmin(admin.ModelAdmin):
    list_display = ("id", "user", "created_at", "expires_at", "used_at")
    search_fields = ("user__username", "user__email")
    ordering = ("-created_at",)


admin.site.register(models.User, UserModelAdmin)
admin.site.register(models.EmailVerificationToken, EmailVerificationTokenModelAdmin)
admin.site.register(models.PasswordResetToken, PasswordResetTokenModelAdmin)
admin.site.register(models.Board, BoardModelAdmin)
admin.site.register(models.BoardUser, BoardUserModelAdmin)
admin.site.register(models.Habit, HabitModelAdmin)
admin.site.register(models.Expense, ExpenseModelAdmin)
admin.site.register(models.ExpenseCategory, ExpenseCategoryModelAdmin)
admin.site.register(models.PushToken, PushTokenModelAdmin)
