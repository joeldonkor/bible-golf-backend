"""Serializers for the client's `User`, `AuthSession` and auth requests."""

import logging

from django.contrib.auth import authenticate, password_validation
from django.contrib.auth.tokens import default_token_generator
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.utils.encoding import force_bytes, force_str
from django.utils.http import urlsafe_base64_decode, urlsafe_base64_encode
from rest_framework import serializers
from rest_framework_simplejwt.tokens import RefreshToken

from .emails import send_password_reset_email
from .models import User

logger = logging.getLogger(__name__)


class UserSerializer(serializers.ModelSerializer):
    """Mirrors `src/types/auth.ts#User` once camelised by the renderer."""

    level = serializers.CharField(read_only=True)
    created_at = serializers.DateTimeField(source="date_joined", read_only=True)
    avatar_url = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = (
            "id",
            "email",
            "display_name",
            "avatar_url",
            "role",
            "level",
            "xp",
            "created_at",
        )
        read_only_fields = fields

    def get_avatar_url(self, obj: User) -> str | None:
        # The client's type is `string | null`; empty strings would render as a
        # broken image instead of the initials fallback.
        return obj.avatar_url or None


class TokenPairSerializer(serializers.Serializer):
    access = serializers.CharField(read_only=True)
    refresh = serializers.CharField(read_only=True)


class AuthSessionSerializer(serializers.Serializer):
    """`{ user, tokens }` -- the body `login` and `register` return."""

    user = UserSerializer(read_only=True)
    tokens = TokenPairSerializer(read_only=True)

    @staticmethod
    def for_user(user: User) -> dict:
        refresh = RefreshToken.for_user(user)
        return {
            "user": user,
            "tokens": {"access": str(refresh.access_token), "refresh": str(refresh)},
        }


class LoginSerializer(serializers.Serializer):
    email = serializers.EmailField()
    password = serializers.CharField(write_only=True, trim_whitespace=False)

    def validate(self, attrs):
        user = authenticate(
            request=self.context.get("request"),
            username=attrs["email"].lower().strip(),
            password=attrs["password"],
        )
        if user is None:
            # One message for "no such account" and "wrong password" so the
            # endpoint can't be used to enumerate registered emails.
            raise serializers.ValidationError(
                {"detail": "Incorrect email or password."}, code="invalid_credentials"
            )
        if not user.is_active:
            raise serializers.ValidationError(
                {"detail": "This account has been deactivated."}, code="inactive"
            )
        attrs["user"] = user
        return attrs


class RegisterSerializer(serializers.Serializer):
    email = serializers.EmailField()
    # Bounds match the client's zod schema so the two agree on what's valid.
    display_name = serializers.CharField(min_length=2, max_length=40)
    password = serializers.CharField(
        write_only=True, min_length=6, max_length=72, trim_whitespace=False
    )

    def validate_email(self, value: str) -> str:
        value = value.lower().strip()
        if User.objects.filter(email=value).exists():
            raise serializers.ValidationError("That email is already registered.")
        return value

    def validate_password(self, value: str) -> str:
        password_validation.validate_password(value)
        return value

    @transaction.atomic
    def create(self, validated_data) -> User:
        return User.objects.create_user(
            email=validated_data["email"],
            password=validated_data["password"],
            display_name=validated_data["display_name"].strip(),
        )


class ProfileUpdateSerializer(serializers.ModelSerializer):
    """The handful of fields a player may change about themselves."""

    class Meta:
        model = User
        fields = ("display_name", "avatar_url", "title")
        extra_kwargs = {
            "display_name": {"min_length": 2, "max_length": 40},
            "avatar_url": {"required": False, "allow_blank": True},
            "title": {"required": False, "allow_blank": True},
        }


class PasswordResetRequestSerializer(serializers.Serializer):
    email = serializers.EmailField()

    def save(self):
        # Stored emails are lowercased at registration.
        email = self.validated_data["email"].lower().strip()
        user = User.objects.filter(email=email, is_active=True).first()
        if user is None:
            return  # silently succeed — never reveal whether email exists
        uid = urlsafe_base64_encode(force_bytes(user.pk))
        token = default_token_generator.make_token(user)
        try:
            send_password_reset_email(user, uid, token)
        except Exception:
            # A mail outage must answer exactly like an unknown address, or the
            # endpoint becomes a way to enumerate accounts.
            logger.exception("password_reset_email_failed", extra={"user_id": str(user.pk)})


class PasswordResetConfirmSerializer(serializers.Serializer):
    uid = serializers.CharField()
    token = serializers.CharField()
    password = serializers.CharField(min_length=6, max_length=72)

    def validate(self, attrs):
        try:
            pk = force_str(urlsafe_base64_decode(attrs["uid"]))
            user = User.objects.get(pk=pk)
        except (User.DoesNotExist, ValueError, TypeError) as exc:
            raise serializers.ValidationError({"uid": "Invalid reset link."}) from exc
        if not default_token_generator.check_token(user, attrs["token"]):
            raise serializers.ValidationError(
                {"token": "This link has expired or is invalid."}
            )
        try:
            password_validation.validate_password(attrs["password"], user)
        except DjangoValidationError as exc:
            raise serializers.ValidationError({"password": list(exc.messages)}) from exc
        attrs["user"] = user
        return attrs

    def save(self):
        user = self.validated_data["user"]
        user.set_password(self.validated_data["password"])
        user.save(update_fields=["password"])
