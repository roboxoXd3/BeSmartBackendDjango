"""The signed-in user's notifications (notifications table)."""
from drf_spectacular.utils import OpenApiResponse, extend_schema, inline_serializer
from rest_framework import permissions, serializers, status
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import Notification
from .serializers import NotificationMarkReadSerializer, NotificationSerializer


def _mine(request):
    return Notification.objects.filter(user_id=request.user.id)


class NotificationListView(APIView):
    """GET: list (newest first). DELETE: clear all."""
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(summary="List my notifications", responses={200: NotificationSerializer(many=True)})
    def get(self, request):
        qs = _mine(request).order_by('-created_at')
        if request.query_params.get('unread') in ('1', 'true', 'yes'):
            qs = qs.filter(read=False)
        return Response(NotificationSerializer(qs, many=True).data)

    @extend_schema(summary="Delete all my notifications",
                   responses={200: inline_serializer("NotificationsCleared", {"deleted": serializers.IntegerField()})})
    def delete(self, request):
        deleted, _ = _mine(request).delete()
        return Response({"deleted": deleted})


class NotificationMarkReadView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(summary="Mark notifications read", request=NotificationMarkReadSerializer,
                   responses={200: inline_serializer("NotificationsMarked", {"updated": serializers.IntegerField()})})
    def post(self, request):
        ser = NotificationMarkReadSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        qs = _mine(request).filter(read=False)
        ids = ser.validated_data.get('ids')
        if ids is not None:
            qs = qs.filter(id__in=ids)
        return Response({"updated": qs.update(read=True)})


class NotificationDetailView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(summary="Delete one of my notifications",
                   responses={204: None, 404: OpenApiResponse(description="Not found.")})
    def delete(self, request, pk):
        deleted, _ = _mine(request).filter(id=pk).delete()
        if not deleted:
            return Response({"error": "Notification not found."}, status=status.HTTP_404_NOT_FOUND)
        return Response(status=status.HTTP_204_NO_CONTENT)
