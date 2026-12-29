from rest_framework import serializers


class StrictInputSerializer(serializers.Serializer):
    def to_internal_value(self, data):
        if not isinstance(data, dict) or data.keys() - self.fields.keys():
            raise serializers.ValidationError({"nonFieldErrors": "Unexpected fields or JSON type."})
        return super().to_internal_value(data)


class LoginSerializer(StrictInputSerializer):
    username = serializers.CharField(max_length=150)
    password = serializers.CharField(max_length=256, trim_whitespace=False,
                                     write_only=True, style={"input_type": "password"})

    def to_internal_value(self, data):
        if isinstance(data, dict):
            errors = {key: "Expected a string." for key in self.fields
                      if key in data and not isinstance(data[key], str)}
            if errors:
                raise serializers.ValidationError(errors)
        return super().to_internal_value(data)


class LogoutSerializer(StrictInputSerializer):
    pass


class PublicUserSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    alias = serializers.CharField()


class SessionSerializer(serializers.Serializer):
    user = PublicUserSerializer(allow_null=True)
    csrfToken = serializers.CharField()


class LocationSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    openRuns = serializers.IntegerField(min_value=0)
    openSlots = serializers.IntegerField(min_value=0)


class HealthSerializer(serializers.Serializer):
    ok = serializers.BooleanField()


class ErrorSerializer(serializers.Serializer):
    code = serializers.CharField()
    message = serializers.CharField()
    fields = serializers.DictField(child=serializers.CharField())
