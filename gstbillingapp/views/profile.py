# Django imports
from django.contrib.auth import update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import render, redirect, get_object_or_404
from django.views.decorators.http import require_POST

from django.utils import timezone

from .. import business_mail

# Models
from ..models import UserProfile

# Forms
from ..forms import UserProfileForm


# ================= User Management =============================
@login_required
def user_profile(request):
    from .presence import device_info, _active_count
    context = {}
    user_profile = get_object_or_404(UserProfile, user=request.user)
    context['user_profile'] = user_profile
    context['devices'] = device_info(request.user)
    context['devices_online'] = _active_count(request.user)
    context['this_device_token'] = request.session.get('device_token', '')
    # Telegram login notifications — shown only when a platform admin has allowed them.
    from .telegram_ui import login_alert_block
    context['login_alerts'] = login_alert_block(request.user)
    return render(request, 'profile/user_profile.html', context)


@login_required
@require_POST
def change_password(request):
    """Set a new password for the signed-in user. By request, the current password is
    NOT required (the user is already authenticated); we only take the new password and
    a confirmation. update_session_auth_hash keeps THIS session logged in after the
    change instead of Django's default sign-out."""
    new = request.POST.get("new_password") or ""
    confirm = request.POST.get("confirm_password") or ""
    if len(new) < 4:
        return JsonResponse({"error": "Password must be at least 4 characters."}, status=400)
    if new != confirm:
        return JsonResponse({"error": "The two passwords do not match."}, status=400)
    request.user.set_password(new)
    request.user.save()
    update_session_auth_hash(request, request.user)
    return JsonResponse({"message": "Password changed successfully."})


@login_required
def user_profile_edit(request):
    context = {}
    user_profile = get_object_or_404(UserProfile, user=request.user)
    context['user_profile_form'] = UserProfileForm(instance=user_profile, user=request.user)
    # Login notifications and Mail are changed here; the profile page only shows them.
    from .telegram_ui import login_alert_block
    context['user_profile'] = user_profile
    context['login_alerts'] = login_alert_block(request.user)

    if request.method == "POST":
        before = (user_profile.business_email or "").strip().lower()
        user_profile_form = UserProfileForm(request.POST, instance=user_profile, user=request.user)
        saved = user_profile_form.save()
        # Mail is sent from the business email, so a new address is an unverified one.
        if (saved.business_email or "").strip().lower() != before and saved.smtp_verified_at:
            saved.smtp_verified_at = None
            saved.save(update_fields=["smtp_verified_at"])
        return redirect('user_profile')
    return render(request, 'profile/user_profile_edit.html', context)


# ================= Mail (Gmail App Password) ===================
@login_required
@require_POST
def mail_password(request):
    """Save or clear the business's Gmail App Password. Write-only: the reply never
    carries it back, and the page never shows it again."""
    profile = get_object_or_404(UserProfile, user=request.user)
    if request.POST.get("clear"):
        business_mail.clear_password(profile)
        return JsonResponse({"message": "App Password removed. Mail won't be sent until "
                                        "you add one again."})
    try:
        business_mail.save_password(profile, request.POST.get("app_password"))
    except business_mail.MailError as e:
        return JsonResponse({"error": str(e)}, status=400)
    return JsonResponse({"message": "Saved. Press Verify to send yourself a test mail."})


@login_required
@require_POST
def mail_bcc(request):
    """Set (or clear) the hidden copy that goes with every mail the business sends."""
    profile = get_object_or_404(UserProfile, user=request.user)
    try:
        saved = business_mail.save_bcc(profile, request.POST.get("bcc"))
    except business_mail.MailError as e:
        return JsonResponse({"error": str(e)}, status=400)
    return JsonResponse({"bcc": saved,
                         "message": ("Every mail now goes with a hidden copy to %s." % saved)
                         if saved else "BCC removed."})


@login_required
@require_POST
def mail_verify(request):
    """Send the business a test mail from its own Gmail, and say what happened."""
    profile = get_object_or_404(UserProfile, user=request.user)
    ok, message = business_mail.verify(profile)
    return JsonResponse({"ok": ok, "message": message,
                         "verified_at": (timezone.localtime(profile.smtp_verified_at)
                                         .strftime("%d %b %Y, %I:%M %p")
                                         if profile.smtp_verified_at else "")},
                        status=200 if ok else 400)