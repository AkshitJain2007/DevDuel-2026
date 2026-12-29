"""Contract fields for strict JSON input and public projections."""

from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from .models import ParcelSize, QuestStatus, ReportReason, RunStatus
from .serializers import PublicUserSerializer, StrictInputSerializer


class PublicId(serializers.UUIDField):
    def to_internal_value(self, data):
        if not isinstance(data, str):
            self.fail("invalid")
        value = super().to_internal_value(data)
        if data.lower() != str(value):
            self.fail("invalid")
        return value


@extend_schema_field({"type": "boolean", "enum": [True], "description": "Must be true."})
class Consent(serializers.BooleanField):
    def to_internal_value(self, data):
        if data is not True:
            raise serializers.ValidationError("Must be true.")
        return True


class AskInput(StrictInputSerializer):
    locationId = PublicId()
    parcelRef = serializers.RegexField(r"\APKG-[A-Z0-9]{4,12}\Z", trim_whitespace=False)
    size = serializers.ChoiceField(
        choices=ParcelSize.choices, error_messages={"invalid_choice": "Choose SMALL or MEDIUM."}
    )
    prepaid = Consent()
    authorized = Consent()
    runId = PublicId(required=False)


class QuestOutput(serializers.Serializer):
    id = serializers.UUIDField()
    requester = PublicUserSerializer(source="requester.profile")
    locationId = serializers.UUIDField(source="location_id")
    size = serializers.ChoiceField(choices=ParcelSize.choices)
    status = serializers.ChoiceField(choices=QuestStatus.choices)
    runId = serializers.UUIDField(source="run_id", allow_null=True)
    runner = PublicUserSerializer(source="run.runner.profile", allow_null=True)
    expiresAt = serializers.DateTimeField(source="expires_at")
    holdUntil = serializers.DateTimeField(source="hold_until", allow_null=True)
    assignmentId = serializers.UUIDField(source="current_assignment", allow_null=True)
    onHold = serializers.BooleanField(source="on_hold")
    updatedAt = serializers.DateTimeField(source="updated_at")


class QuestDetail(serializers.Serializer):
    quest = QuestOutput()
    parcelRef = serializers.CharField(allow_null=True)
    canChat = serializers.BooleanField()


class JsonInteger(serializers.IntegerField):
    def to_internal_value(self, data):
        if type(data) is not int:
            self.fail("invalid")
        return super().to_internal_value(data)


@extend_schema_field({"type": "integer", "enum": [5, 10, 15]})
class Duration(JsonInteger):
    def to_internal_value(self, data):
        value = super().to_internal_value(data)
        if value not in (5, 10, 15):
            raise serializers.ValidationError("Choose 5, 10 or 15 minutes.")
        return value


class PingInput(StrictInputSerializer):
    locationId = PublicId()
    capacity = JsonInteger(min_value=1, max_value=5)
    durationMinutes = Duration()


class RunOutput(serializers.Serializer):
    id = serializers.UUIDField()
    runner = PublicUserSerializer(source="runner.profile")
    locationId = serializers.UUIDField(source="location_id")
    capacity = serializers.IntegerField(min_value=1, max_value=5)
    available = serializers.IntegerField(source="free", min_value=0, max_value=5)
    status = serializers.ChoiceField(choices=RunStatus.choices)
    expiresAt = serializers.DateTimeField(source="expires_at")


class AddInput(StrictInputSerializer):
    runId = PublicId()
    expectedStatus = serializers.ChoiceField(
        choices=[QuestStatus.HELD, QuestStatus.PENDING],
        error_messages={"invalid_choice": "Choose HELD or PENDING."},
    )


class CollectInput(StrictInputSerializer):
    assignmentId = PublicId()
    authorized = Consent()


class EmptyInput(StrictInputSerializer):
    """Only the empty JSON object is accepted."""


class SkipInput(StrictInputSerializer):
    runId = PublicId()


class ReportInput(StrictInputSerializer):
    reason = serializers.ChoiceField(
        choices=ReportReason.choices, error_messages={"invalid_choice": "Choose a supported report reason."}
    )


class ReportReceipt(serializers.Serializer):
    id = serializers.UUIDField()
    status = serializers.ChoiceField(choices=["OPEN"])


class Issuance(serializers.Serializer):
    code = serializers.RegexField(r"\A[0-9]{6}\Z", read_only=True, min_length=6, max_length=6)
    expiresAt = serializers.DateTimeField(source="expires_at", read_only=True)


class HandoverCode(serializers.RegexField):
    def __init__(self):
        super().__init__(r"\A[0-9]{6}\Z", trim_whitespace=False, write_only=True)

    def to_internal_value(self, data):
        if not isinstance(data, str):
            self.fail("invalid")
        return super().to_internal_value(data)


class VerifyInput(StrictInputSerializer):
    assignmentId = PublicId()
    code = HandoverCode()
