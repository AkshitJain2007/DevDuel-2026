from uuid import UUID

from django.views.decorators.debug import sensitive_variables
from drf_spectacular.utils import OpenApiExample, OpenApiParameter, OpenApiResponse, extend_schema

from . import custody, reports, schema, workflow_reads as reads, workflows
from .api import ApiError, CoreView, mutation, ok
from .workflow_serializers import (
    AddInput, AskInput, CollectInput, EmptyInput, Issuance, PingInput, PublicId, QuestDetail,
    QuestOutput, ReportInput, ReportReceipt, RunOutput, SkipInput, VerifyInput,
)

KEY = OpenApiParameter(
    "Idempotency-Key", UUID, OpenApiParameter.HEADER, required=True,
    description="Fresh UUID per intent. Reuse it and the original body when retrying.",
)
WRITE = [schema.CSRF, KEY]
EMPTY = {"application/json": {"type": "object", "additionalProperties": False, "example": {}}}
QUEST = schema.envelope("QuestResponse", "data", QuestOutput())
QUESTS = schema.envelope("QuestListResponse", "data", QuestOutput(many=True))
DETAIL = schema.envelope("QuestDetailResponse", "data", QuestDetail())


def responses(output, example, *, status=200, errors=None, alternatives=None):
    codes = {400: "INVALID", 401: "LOGIN_REQUIRED", 404: "NOT_FOUND", 503: "UNAVAILABLE"}
    codes.update(errors or {})
    return {
        status: schema.success(output, example, **(alternatives or {})),
        **{code: OpenApiResponse(response=schema.ERROR, description=description)
           for code, description in codes.items()},
    }


def param(request, name):
    params = request.query_params
    if set(params) != {name} or len(params.getlist(name)) != 1:
        raise ApiError("INVALID", "Check the query parameters.", 400, {name: "Required once."})
    return params[name]


class AskView(CoreView):
    serializer_class = AskInput
    authorize_mutation = staticmethod(workflows.prepare_ask)

    @extend_schema(
        summary="Ask for pickup, optionally reserving a specific run",
        request=AskInput, parameters=[*WRITE, schema.RETRY],
        examples=[
            OpenApiExample(name, request_only=True, value={
                "locationId": schema.LOCATION, "parcelRef": "PKG-DEMO1", "size": "SMALL",
                "prepaid": True, "authorized": True, **target,
            })
            for name, target in (("Open request", {}), ("Reserve a slot", {"runId": schema.RUN["id"]}))
        ],
        responses=responses(QUEST, schema.PENDING, status=201, alternatives={"Reserved": schema.HELD}, errors={
            403: "CSRF, SELF", 409: "DUPLICATE, FULL, CLOSED, KEY_REUSED",
            410: "EXPIRED", 429: "LIMITED",
        }),
    )
    @mutation("ask", status=201)
    def post(self, request, *, data, access):
        return workflows.ask(
            user=request.user, data=data, location=access,
            request_id=UUID(request.headers["Idempotency-Key"]),
        )

    def mutation_data(self, *, user, access, resource_id):
        return reads.quest_data(user, resource_id)


class MyQuestsView(CoreView):
    accepts_query = True
    @extend_schema(
        summary="My requests or runner history",
        parameters=[OpenApiParameter("as", str, enum=["requester", "runner"], required=True)],
        responses=responses(QUESTS, [schema.ACCEPTED]),
    )
    def get(self, request):
        return ok(QuestOutput(reads.mine(request.user, param(request, "as")), many=True).data)


class QuestDetailView(CoreView):
    @extend_schema(summary="Participant-only quest details", responses=responses(DETAIL, {
        "quest": schema.ACCEPTED, "parcelRef": "PKG-DEMO1", "canChat": True,
    }))
    def get(self, request, q: UUID):
        return ok(reads.detail(request.user, q))


RUN = schema.envelope("RunResponse", "data", RunOutput())
RUNS = schema.envelope("RunListResponse", "data", RunOutput(many=True))


class RunsView(CoreView):
    accepts_query = True
    serializer_class = PingInput
    authorize_mutation = staticmethod(workflows.prepare_ping)

    @extend_schema(
        summary="Available runs at a pickup location, excluding your own",
        parameters=[OpenApiParameter("locationId", UUID, required=True)],
        responses=responses(RUNS, [schema.RUN]),
    )
    def get(self, request):
        location_id = PublicId().run_validation(param(request, "locationId"))
        return ok(RunOutput(reads.discover(request.user, location_id), many=True).data)

    @extend_schema(
        summary="Ping to offer pickup capacity",
        parameters=[*WRITE, schema.RETRY], request=PingInput,
        examples=[OpenApiExample("Offer pickup", request_only=True, value={
            "locationId": schema.LOCATION, "capacity": 2, "durationMinutes": 10,
        })],
        responses=responses(RUN, schema.RUN, status=201, errors={
            403: "CSRF", 409: "RUN_EXISTS, CLOSED, KEY_REUSED", 429: "LIMITED",
        }),
    )
    @mutation("ping", status=201)
    def post(self, request, *, data, access):
        return workflows.ping(
            user=request.user, data=data, location=access,
            request_id=UUID(request.headers["Idempotency-Key"]),
        )

    def mutation_data(self, *, user, access, resource_id):
        return reads.run_data(user, resource_id)


class MyRunsView(CoreView):
    @extend_schema(summary="My current and recent runs", responses=responses(RUNS, [schema.RUN]))
    def get(self, request):
        return ok(RunOutput(reads.my_runs(request.user), many=True).data)


class CandidatesView(CoreView):
    @extend_schema(
        summary="Eligible pickup previews with this run's holds first",
        responses=responses(QUESTS, [schema.PENDING], errors={409: "CLOSED", 410: "EXPIRED"}),
    )
    def get(self, request, r: UUID):
        return ok(QuestOutput(reads.candidates(request.user, r), many=True).data)


class AddView(CoreView):
    serializer_class = AddInput
    authorize_mutation = staticmethod(workflows.prepare_candidate)

    @extend_schema(
        summary="Accept a pending request or convert your own reservation",
        parameters=WRITE, request=AddInput,
        examples=[OpenApiExample("Accept candidate", request_only=True, value={
            "runId": schema.RUN["id"], "expectedStatus": "PENDING",
        })],
        responses=responses(QUEST, schema.ACCEPTED, errors={
            403: "CSRF, SELF, FORBIDDEN",
            409: "TAKEN, FULL, CLOSED, INVALID_STATE, ON_HOLD, KEY_REUSED", 410: "EXPIRED",
        }),
    )
    @mutation("add")
    def post(self, request, q: UUID, *, data, access):
        return workflows.add(
            user=request.user, data=data, run=access, quest_id=q,
            request_id=UUID(request.headers["Idempotency-Key"]),
        )

    def mutation_data(self, *, user, access, resource_id):
        return reads.accepted_data(user, access, resource_id)


class RunnerCustodyView(CoreView):
    authorize_mutation = staticmethod(custody.prepare_runner)

    def mutation_data(self, *, user, access, resource_id):
        return reads.accepted_data(user, access.run, resource_id)


class CollectView(RunnerCustodyView):
    serializer_class = CollectInput

    @extend_schema(
        summary="Confirm authorized pickup for the current assignment",
        description="The assigned runner must confirm permission before the run deadline.",
        parameters=WRITE, request=CollectInput,
        examples=[OpenApiExample("Confirm pickup", request_only=True, value={
            "assignmentId": schema.ACCEPTED["assignmentId"], "authorized": True,
        })],
        responses=responses(QUEST, schema.ACCEPTED | {"status": "COLLECTED"}, errors={
            403: "CSRF, FORBIDDEN", 409: "INVALID_STATE, CLOSED, ON_HOLD, KEY_REUSED",
            410: "EXPIRED",
        }),
    )
    @mutation("collect")
    def post(self, request, q: UUID, *, data, access):
        return custody.collect(request.user, access, UUID(request.headers["Idempotency-Key"]))


class CodeView(CoreView):
    serializer_class = EmptyInput
    authorize_mutation = staticmethod(custody.prepare_issue)

    @extend_schema(
        summary="Issue a five-minute handover code to the requester",
        description=(
            "Send {} at physical handover. Only the first successful response reveals the code. "
            "A new key may replace it after 30 seconds. Replacement preserves failed attempts."
        ),
        parameters=[*WRITE, schema.RETRY],
        request=EMPTY,
        responses=responses(schema.envelope("IssuanceResponse", "data", Issuance()), schema.ISSUANCE, errors={
            403: "CSRF", 409: "INVALID_STATE, ON_HOLD, CODE_ALREADY_ISSUED, KEY_REUSED",
            429: "LIMITED",
        }),
    )
    @mutation("code")
    def post(self, request, q: UUID, *, data, access):
        return custody.issue(request.user, access, UUID(request.headers["Idempotency-Key"]))


class VerifyView(RunnerCustodyView):
    serializer_class = VerifyInput

    @extend_schema(
        summary="Confirm handover and complete the assigned pickup",
        description=(
            "Send the six ASCII digits as a string. Five incorrect checks block verification "
            "for ten minutes. Retry the same intent with its original key and body."
        ),
        parameters=[*WRITE, schema.RETRY], request=VerifyInput,
        examples=[OpenApiExample("Synthetic receipt", request_only=True, value={
            "assignmentId": schema.ACCEPTED["assignmentId"], "code": schema.ISSUANCE["code"],
        })],
        responses=responses(QUEST, schema.ACCEPTED | {"status": "COMPLETED"}, errors={
            403: "CSRF", 409: "INVALID_STATE, ON_HOLD, CODE_INVALID, KEY_REUSED",
            410: "CODE_EXPIRED", 429: "LIMITED",
        }),
    )
    @mutation("verify")
    @sensitive_variables()
    def post(self, request, q: UUID, *, data, access):
        return custody.verify(
            request.user, access, data["code"], UUID(request.headers["Idempotency-Key"])
        )


def run_action(status):
    return responses(RUN, schema.RUN | {"status": status, "available": 0}, errors={
        403: "CSRF", 409: "INVALID_STATE, KEY_REUSED", 410: "EXPIRED",
    })


class RunActionView(CoreView):
    serializer_class = EmptyInput
    authorize_mutation = staticmethod(workflows.prepare_run)

    def mutation_data(self, *, user, access, resource_id):
        return reads.run_data(user, resource_id)


class LockView(RunActionView):
    @extend_schema(
        summary="Stop intake and release holds, preserving accepted pickups",
        description="Only the owner of an open run can lock it. An empty locked run closes.",
        parameters=WRITE, request=EMPTY, responses=run_action("LOCKED"),
    )
    @mutation("lock")
    def post(self, request, r: UUID, *, data, access):
        return workflows.stop_intake(
            user=request.user, run=access, abort=False, request_id=UUID(request.headers["Idempotency-Key"])
        )


class AbortView(RunActionView):
    @extend_schema(
        summary="End an open or locked run and release uncollected pickups",
        description="Owner only. Collected or protected work stays linked.",
        parameters=WRITE, request=EMPTY, responses=run_action("ABORTED"),
    )
    @mutation("abort")
    def post(self, request, r: UUID, *, data, access):
        return workflows.stop_intake(
            user=request.user, run=access, abort=True, request_id=UUID(request.headers["Idempotency-Key"])
        )


class SkipView(CoreView):
    serializer_class = SkipInput
    authorize_mutation = staticmethod(workflows.prepare_candidate)

    @extend_schema(
        summary="Dismiss a candidate for this run and release its reservation",
        parameters=WRITE, request=SkipInput,
        examples=[OpenApiExample("Dismiss candidate", request_only=True, value={"runId": schema.RUN["id"]})],
        responses=responses(QUEST, schema.PENDING, errors={
            403: "CSRF, SELF, FORBIDDEN",
            409: "TAKEN, FULL, CLOSED, INVALID_STATE, ON_HOLD, KEY_REUSED", 410: "EXPIRED",
        }),
    )
    @mutation("skip")
    def post(self, request, q: UUID, *, data, access):
        return workflows.skip(
            user=request.user, run=access, quest_id=q, request_id=UUID(request.headers["Idempotency-Key"])
        )

    def mutation_data(self, *, user, access, resource_id):
        return reads.skipped_data(user, access, resource_id)


class CancelView(CoreView):
    serializer_class = EmptyInput
    authorize_mutation = staticmethod(workflows.prepare_cancel)

    @extend_schema(
        summary="Cancel your pending, held or accepted request before collection",
        parameters=WRITE, request=EMPTY, responses=responses(QUEST, schema.PENDING | {"status": "CANCELLED"}, errors={
            403: "CSRF", 409: "INVALID_STATE, ON_HOLD, KEY_REUSED", 410: "EXPIRED",
        }),
    )
    @mutation("cancel")
    def post(self, request, q: UUID, *, data, access):
        return workflows.cancel(
            user=request.user, quest=access, request_id=UUID(request.headers["Idempotency-Key"])
        )

    def mutation_data(self, *, user, access, resource_id):
        return reads.quest_data(user, resource_id)


class ReportView(CoreView):
    serializer_class = ReportInput
    authorize_mutation = staticmethod(reports.prepare_report)

    @extend_schema(
        summary="Report an accepted, collected or completed pickup",
        description="Participants only. One open report per pickup and three reports per account per hour.",
        parameters=[*WRITE, schema.RETRY], request=ReportInput,
        examples=[OpenApiExample("Report a pickup", request_only=True, value={"reason": "UNRESPONSIVE"})],
        responses=responses(schema.envelope("ReportResponse", "data", ReportReceipt()),
                            {"id": "f606f606-1234-4134-9123-000000000006", "status": "OPEN"}, status=201,
                            errors={403: "CSRF", 409: "DUPLICATE, ON_HOLD, INVALID_STATE, KEY_REUSED",
                                    410: "EXPIRED", 429: "LIMITED"}),
    )
    @mutation("report", status=201)
    def post(self, request, q: UUID, *, data, access):
        return reports.open_report(
            user=request.user, assignment=access, reason=data["reason"],
            request_id=UUID(request.headers["Idempotency-Key"]),
        )

    def mutation_data(self, *, user, access, resource_id):
        return reports.receipt(user=user, assignment=access, resource_id=resource_id)
