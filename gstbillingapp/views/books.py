# Django imports
import csv
from django.core.paginator import Paginator
from django.http import JsonResponse, HttpResponse
from django.views.decorators.http import require_POST
from django.contrib.auth.decorators import login_required
from django.shortcuts import render, redirect, get_object_or_404
from django.db.models import Sum, Case, When, FloatField, F, Q
from django.utils import timezone
from django.urls import reverse

# Models
from ..models import (
    Invoice, Book, BookLog,
    UserProfile, Customer
)

# Forms
from ..forms import BookLogForm, BookLogFullForm

# Utility functions
from ..utils import (
    recalculate_book_current_balance,
    round_to_rupee,
)
from ..templatetags.money import format_inr_smart
from ..syncup_messages import delete_booklog
from .. import ledger_sheet

# Python imports
import json
import datetime
import num2words

# ===================== Book views =============================
def _filtered_books(request):
    qs = (Book.objects.filter(user=request.user).exclude(customer_id__isnull=True)
          .select_related('customer').order_by('customer__customer_name'))
    q = (request.GET.get('q') or '').strip()
    if q:
        qs = qs.filter(customer__customer_name__icontains=q)
    sort = request.GET.get('sort')
    if sort == 'balance':
        qs = qs.order_by('current_balance')
    elif sort == '-balance':
        qs = qs.order_by('-current_balance')
    return qs, q


@login_required
def books(request):
    qs, q = _filtered_books(request)
    paginator = Paginator(qs, 25)
    page_obj = paginator.get_page(request.GET.get('page'))
    params = request.GET.copy()
    params.pop('page', None)
    return render(request, 'books/books.html', {
        'book_list': page_obj, 'page_obj': page_obj, 'total_count': paginator.count,
        'q': q, 'querystring': params.urlencode(),
    })


@login_required
def books_export(request):
    qs, _q = _filtered_books(request)
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename="books.csv"'
    writer = csv.writer(response)
    writer.writerow(['Customer', 'Current Balance'])
    for b in qs:
        writer.writerow([b.customer.customer_name, b.current_balance])
    return response

@login_required
def book_logs(request, book_id):
    context = {}
    book = get_object_or_404(Book, id=book_id, user=request.user)
    book_logs = BookLog.objects.filter(parent_book=book).order_by('-date')
    context['book'] = book
    context['user_profile'] = get_object_or_404(UserProfile, user=request.user)
    context['nav_hide'] = request.GET.get('nav') or ''

    totals = book_logs.aggregate(
        total_paid=Sum(Case(When(change_type=0, then=F('change')), output_field=FloatField())),
        total_purchased=Sum(Case(When(change_type=1, then=F('change')), output_field=FloatField())),
        total_returned=Sum(Case(When(change_type=2, then=F('change')), output_field=FloatField())),
        total_others=Sum(Case(When(change_type=3, then=F('change')), output_field=FloatField())),
    )
    # Fill in context with totals, using 0 if None
    total_purchased = totals['total_purchased'] or 0
    total_paid = totals['total_paid'] or 0
    total_returned = totals['total_returned'] or 0
    total_others = totals['total_others'] or 0
    total_balance = abs(total_purchased) - (abs(total_paid) + abs(total_returned) + abs(total_others))
    # Calculate balance (absolute value if you want it always positive)
    context['total_balance'] = total_balance
    context['total_balance_word'] = num2words.num2words(abs(int(context['total_balance'])), lang='en_IN').title()
    context['total_purchased'] = abs(total_purchased)
    context['total_paid'] = abs(total_paid)
    context['total_returned'] = abs(total_returned)
    context['total_others'] = abs(total_others)
    if request.GET.get('filter') == 'paid':
        book_logs = book_logs.filter(change_type=0)
    elif request.GET.get('filter') == 'purchased':
        book_logs = book_logs.filter(change_type=1)
    elif request.GET.get('filter') == 'returned':
        book_logs = book_logs.filter(change_type=2)
    elif request.GET.get('filter') == 'others':
        book_logs = book_logs.filter(change_type=3)
    else:
        book_logs = book_logs.all()
    context['book_logs'] = book_logs
    return render(request, 'books/book_logs.html', context)


@login_required
def book_logs_add(request, book_id):
    context = {}
    book = get_object_or_404(Book, id=book_id, user=request.user)
    book_logs = BookLog.objects.filter(parent_book=book)
    context['book'] = book
    context['book_logs'] = book_logs
    context['form'] = BookLogForm()

    if request.method == "POST":
        book_log_form = BookLogForm(request.POST)
        invoice_no = request.POST["invoice_no"]
        invoice = None
        if invoice_no:
            try:
                invoice_no = int(invoice_no)
                invoice = Invoice.objects.get(user=request.user, invoice_number=invoice_no)
            except:
                context['error_message'] = "Incorrect invoice number %s"%(invoice_no,)
                return render(request, 'books/book_logs_add.html', context)
                context['form'] = book_log_form
                return render(request, 'books/book_logs_add.html', context)

        book_log = book_log_form.save(commit=False)
        book_log.parent_book = book
        book_log.change = round_to_rupee(book_log.change)   # whole-rupee ledger entries
        if invoice:
            book_log.associated_invoice = invoice
        book_log.save()

        book.current_balance = book.current_balance + book_log.change
        book.last_log = book_log
        book.save()
        recalculate_book_current_balance(book)
        return redirect('book_logs', book.id)

    return render(request, 'books/book_logs_add.html', context)

@login_required
def book_logs_del(request, booklog_id):
    bklg = get_object_or_404(BookLog, id=booklog_id)
    book = get_object_or_404(Book, id=bklg.parent_book.id, user=request.user)
    delete_booklog(bklg)        # a pending staff payment = rejected; the employee is told
    new_total = BookLog.objects.filter(parent_book=book, is_active=True).aggregate(Sum('change'))['change__sum']
    new_last_log = BookLog.objects.filter(parent_book=book, is_active=True).last()
    if not new_total:
        new_total = 0
    book.current_balance = new_total
    book.last_log = new_last_log
    book.save()
    recalculate_book_current_balance(book)
    return redirect('book_logs', book.id)

# ================= Ledger spreadsheet ===========================
# The ledger as an Excel-like grid (ledger_sheet.py). Entries made by an invoice, staff
# payments waiting for approval and inactive entries are shown but locked, so the sheet
# can't pull the ledger out of step with invoices or approvals.
SHEET_TYPES = {0: 'Paid', 1: 'Purchased Items', 2: 'Returned Items', 3: 'Other'}
SHEET_TEXTS = [{'field': 'description', 'label': 'Description', 'max': 600, 'flex': 1}]


def _sheet_lock(entry):
    if entry.associated_invoice_id:
        return "Invoice"
    if entry.change_type not in SHEET_TYPES:
        return entry.get_change_type_display()
    if not entry.is_active:
        return "Waiting approval" if entry.recorded_by_id else "Inactive"
    return ""


def _sheet_row_lock(entry):
    lock = _sheet_lock(entry)
    if lock == "Invoice" and entry.associated_invoice:
        lock = "Invoice %s" % entry.associated_invoice.invoice_number
    return lock


def _sheet_rows(book):
    entries = (BookLog.objects.filter(parent_book=book)
               .select_related('associated_invoice').order_by('date', 'id'))
    return ledger_sheet.rows(entries, SHEET_TYPES, SHEET_TEXTS,
                             lock=_sheet_row_lock, active=lambda e: e.is_active)


@login_required
def book_logs_sheet(request, book_id):
    book = get_object_or_404(Book, id=book_id, user=request.user)
    return render(request, 'sheets/ledger_sheet.html', {
        'title': book.customer.customer_name,
        'crumbs': [('Books', reverse('books')), ('Ledger', reverse('book_logs', args=[book.id]))],
        'back_url': reverse('book_logs', args=[book.id]),
        'balance': book.current_balance,
        'types': list(SHEET_TYPES.values()),
        'rows': _sheet_rows(book),
        'config': ledger_sheet.config(
            reverse('book_logs_sheet_save', args=[book.id]), SHEET_TYPES, SHEET_TEXTS,
            owe_when_positive=False,
            locked_hint="Grey rows come from invoices or are payments waiting for approval; "
                        "they can't be changed here."),
    })


@login_required
@require_POST
def book_logs_sheet_save(request, book_id):
    book = get_object_or_404(Book, id=book_id, user=request.user)

    def finish():
        recalculate_book_current_balance(book)
        book.last_log = (BookLog.objects.filter(parent_book=book, is_active=True)
                         .order_by('-date', '-id').first())
        book.save(update_fields=['last_log'])

    result = ledger_sheet.save(
        request, {e.id: e for e in BookLog.objects.filter(parent_book=book)},
        types=SHEET_TYPES, texts=SHEET_TEXTS, rounding=round_to_rupee,
        make=lambda: BookLog(parent_book=book), remove=delete_booklog,
        lock=_sheet_lock, finish=finish)
    if isinstance(result, JsonResponse):
        return result
    saved, deleted = result
    book.refresh_from_db()
    return JsonResponse({'ok': True, 'saved': saved, 'deleted': deleted,
                         'rows': _sheet_rows(book), 'balance': book.current_balance})

# ================= Full Books Views ===========================
def _filtered_book_logs_full(request):
    """Shared filter for the All-Book-Details list + its CSV export.
    Returns (queryset, filter_context). Mirrors the old AJAX endpoint's filters,
    but server-paginated natively (no jQuery DataTables)."""
    from datetime import timedelta
    from django.utils import timezone

    qs = BookLog.objects.filter(
        parent_book__isnull=False, parent_book__user=request.user
    ).select_related('parent_book__customer', 'associated_invoice')

    change_type = request.GET.get('change_type', 'all')
    date_filter = request.GET.get('date_filter', 'all')
    start_date = request.GET.get('start_date', '')
    end_date = request.GET.get('end_date', '')
    q = request.GET.get('q', '').strip()

    if change_type and change_type != 'all':
        try:
            qs = qs.filter(change_type=int(change_type))
        except (ValueError, TypeError):
            pass

    if date_filter and date_filter != 'all':
        if date_filter == 'today':
            qs = qs.filter(date__date=timezone.now().date())
        elif date_filter == 'week':
            week_start = timezone.now().date() - timedelta(days=timezone.now().weekday())
            qs = qs.filter(date__date__gte=week_start)
        elif date_filter == 'month':
            qs = qs.filter(date__date__gte=timezone.now().date().replace(day=1))
        elif date_filter == 'custom' and start_date and end_date:
            try:
                qs = qs.filter(date__date__gte=start_date, date__date__lte=end_date)
            except Exception:
                pass

    if q:
        qs = qs.filter(
            Q(description__icontains=q) |
            Q(parent_book__customer__customer_name__icontains=q) |
            Q(change__icontains=q)
        )

    qs = qs.order_by('-date')
    return qs, {
        'change_type': change_type, 'date_filter': date_filter,
        'start_date': start_date, 'end_date': end_date, 'q': q,
    }


@login_required
def book_logs_full(request):
    qs, fctx = _filtered_book_logs_full(request)

    # Filtered totals for the summary cards (reflect the active filters).
    totals = qs.aggregate(
        total_paid=Sum(Case(When(change_type=0, then=F('change')), output_field=FloatField())),
        total_purchased=Sum(Case(When(change_type=1, then=F('change')), output_field=FloatField())),
        total_returned=Sum(Case(When(change_type=2, then=F('change')), output_field=FloatField())),
        total_others=Sum(Case(When(change_type=3, then=F('change')), output_field=FloatField())),
    )
    total_purchased = abs(totals['total_purchased'] or 0)
    total_paid = abs(totals['total_paid'] or 0)
    total_returned = abs(totals['total_returned'] or 0)
    total_others = abs(totals['total_others'] or 0)
    total_balance = total_purchased - (total_paid + total_returned + total_others)

    paginator = Paginator(qs, 25)
    page_obj = paginator.get_page(request.GET.get('page'))
    params = request.GET.copy()
    params.pop('page', None)

    context = dict(fctx)
    context['page_obj'] = page_obj
    context['total_count'] = paginator.count
    context['querystring'] = params.urlencode()
    context['total_balance'] = total_balance
    context['total_balance_word'] = num2words.num2words(abs(int(total_balance)), lang='en_IN').title()
    context['total_purchased'] = total_purchased
    context['total_paid'] = total_paid
    context['total_returned'] = total_returned
    context['total_others'] = total_others
    return render(request, 'books/book_logs_full.html', context)


@login_required
def book_logs_full_export(request):
    """Server-side CSV export of the current All-Book-Details filter (all rows)."""
    qs, _ = _filtered_book_logs_full(request)
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename="book-logs-all.csv"'
    writer = csv.writer(response)
    writer.writerow(['Date', 'Type', 'Change', 'Description', 'Customer'])
    for item in qs:
        if not item.parent_book or not item.parent_book.customer:
            continue
        writer.writerow([
            item.date.strftime('%b %d, %Y %I:%M %p') if item.date else '',
            item.get_change_type_display(),
            format_inr_smart(item.change),
            item.description or '',
            item.parent_book.customer.customer_name,
        ])
    return response

@login_required
def book_logs_full_ajax(request):
    """AJAX endpoint for server-side DataTables processing"""
    from datetime import timedelta
    from django.utils import timezone
    
    try:
        draw = int(request.GET.get('draw', 1))
        start = int(request.GET.get('start', 0))
        length = int(request.GET.get('length', 15))
        search_value = request.GET.get('search[value]', '')
        order_column_index = int(request.GET.get('order[0][column]', 0))
        order_direction = request.GET.get('order[0][dir]', 'desc')
        
        # Filter by change_type if provided
        change_type_filter = request.GET.get('change_type', 'all')
        
        # Date range filters
        date_filter = request.GET.get('date_filter', 'all')
        start_date = request.GET.get('start_date', '')
        end_date = request.GET.get('end_date', '')
        
        # Base queryset
        queryset = BookLog.objects.filter(
            parent_book__isnull=False,
            parent_book__user=request.user
        ).select_related('parent_book__customer', 'associated_invoice')
        
        # Apply change_type filter
        if change_type_filter and change_type_filter != 'all':
            try:
                queryset = queryset.filter(change_type=int(change_type_filter))
            except (ValueError, TypeError):
                pass
        
        # Apply date filters
        if date_filter and date_filter != 'all':
            if date_filter == 'today':
                today = timezone.now().date()
                queryset = queryset.filter(date__date=today)
            elif date_filter == 'week':
                week_start = timezone.now().date() - timedelta(days=timezone.now().weekday())
                queryset = queryset.filter(date__date__gte=week_start)
            elif date_filter == 'month':
                month_start = timezone.now().date().replace(day=1)
                queryset = queryset.filter(date__date__gte=month_start)
            elif date_filter == 'custom' and start_date and end_date:
                try:
                    queryset = queryset.filter(date__date__gte=start_date, date__date__lte=end_date)
                except:
                    pass
        
        # Apply search filter
        if search_value:
            queryset = queryset.filter(
                Q(description__icontains=search_value) |
                Q(parent_book__customer__customer_name__icontains=search_value) |
                Q(change__icontains=search_value)
            )
        
        # Total records (before filtering)
        total_records = BookLog.objects.filter(
            parent_book__isnull=False,
            parent_book__user=request.user
        ).count()
        
        # Filtered records count
        filtered_records = queryset.count()
        
        # Calculate filtered totals before pagination
        filtered_totals = queryset.aggregate(
            total_paid=Sum(Case(When(change_type=0, then=F('change')), output_field=FloatField())),
            total_purchased=Sum(Case(When(change_type=1, then=F('change')), output_field=FloatField())),
            total_returned=Sum(Case(When(change_type=2, then=F('change')), output_field=FloatField())),
            total_others=Sum(Case(When(change_type=3, then=F('change')), output_field=FloatField())),
        )
        
        total_purchased = abs(filtered_totals['total_purchased'] or 0)
        total_paid = abs(filtered_totals['total_paid'] or 0)
        total_returned = abs(filtered_totals['total_returned'] or 0)
        total_others = abs(filtered_totals['total_others'] or 0)
        total_balance = total_purchased - (total_paid + total_returned + total_others)
        total_balance_word = num2words.num2words(abs(int(total_balance)), lang='en_IN').title()
        
        # Ordering
        order_columns = ['date', 'change_type', 'change', 'description', 'parent_book__customer__customer_name']
        if 0 <= order_column_index < len(order_columns):
            order_by = order_columns[order_column_index]
            if order_direction == 'desc':
                order_by = '-' + order_by
            queryset = queryset.order_by(order_by)
        else:
            queryset = queryset.order_by('-date')
        
        # Pagination
        queryset = queryset[start:start + length]
        
        # Prepare data
        data = []
        for item in queryset:
            # Skip if parent_book or customer is None
            if not item.parent_book or not item.parent_book.customer:
                continue
                
            # Format date
            date_str = item.date.strftime('%b %d, %Y %I:%M %p') if item.date else ''
            
            # Build actions HTML
            actions_html = '<div class="btn-group" role="group">'
            if item.associated_invoice:
                actions_html += f'<a href="/invoice/{item.associated_invoice.id}" class="btn btn-primary btn-sm btn-curve"><i class="fas fa-file-invoice"></i></a>'
            
            if item.change_type not in [1, 2]:
                actions_html += f'<a href="/book/del/{item.id}" class="btn btn-danger btn-sm btn-curve"><i class="fas fa-trash"></i></a>'
            elif not item.associated_invoice and item.change_type == 1:
                actions_html += f'<a href="/book/del/{item.id}" class="btn btn-danger btn-sm btn-curve"><i class="fas fa-trash"></i></a>'
            
            if not item.is_active:
                actions_html += f'<span class="btn btn-warning btn-sm btn-curve" onclick="markAsActive({item.id},{item.change})"><i class="fas fa-arrow-up"></i></span>'
            
            actions_html += '</div>'
            
            # Row class based on change_type
            if item.is_active and item.change_type == 0:
                row_class = 'table-success'
            elif item.is_active and item.change_type == 1:
                row_class = 'table-danger'
            elif item.is_active and item.change_type == 2:
                row_class = 'table-warning'
            elif item.is_active and item.change_type == 3:
                row_class = 'table-primary'
            else:
                row_class = 'table-secondary'
            
            customer_name = item.parent_book.customer.customer_name if item.parent_book.customer else 'Unknown Customer'
            customer_link = f'<a href="/books/{item.parent_book.id}" class="text-decoration-none text-dark">{customer_name}</a>'
            
            data.append({
                'DT_RowClass': row_class,
                'date': date_str,
                'type': item.get_change_type_display(),
                'change': format_inr_smart(item.change),
                'description': item.description or '',
                'customer': customer_link,
                'actions': actions_html
            })
        
        return JsonResponse({
            'draw': draw,
            'recordsTotal': total_records,
            'recordsFiltered': filtered_records,
            'data': data,
            'totals': {
                'total_purchased': total_purchased,
                'total_paid': total_paid,
                'total_returned': total_returned,
                'total_others': total_others,
                'total_balance': total_balance,
                'total_balance_word': total_balance_word
            }
        })
    except Exception as e:
        import traceback
        error_details = traceback.format_exc()
        print(f"Error in book_logs_full_ajax: {error_details}")  # Log to console
        return JsonResponse({
            'error': str(e),
            'details': error_details
        }, status=500)

@login_required
def book_logs_full_add(request):
    context = {}
    context['form'] = BookLogFullForm(user=request.user)

    if request.method == "POST":
        book_log_form = BookLogFullForm(request.POST, user=request.user)
        if book_log_form.is_valid():
            book_log = book_log_form.save(commit=False)
            book = book_log.parent_book
            book_log.change = round_to_rupee(book_log.change)   # whole-rupee ledger entries
            book_log.save()
            recalculate_book_current_balance(book)
            return redirect('book_logs_full')
    return render(request, 'books/book_logs_full_add.html', context)

# ================= Books API Views ===========================
@login_required
@require_POST
def book_logs_api_active(request):
    booklog_id = request.POST.get('booklog', None)
    change = request.POST.get('change', None)
    # Scoped to this business - a business can only touch its OWN ledger.
    booklog = get_object_or_404(BookLog, id=booklog_id, parent_book__user=request.user)
    booklog.is_active = True
    booklog.save()
    recalculate_book_current_balance(booklog.parent_book)
    return JsonResponse({'status': 'success', 'message': f'Book log ID {booklog_id} marked as active. Change: ₹{change} Updated.'})

@login_required
def customerBookFilter(request):
    books = Book.objects.filter(
        customer__isnull=False,
        customer__user=request.user
    ).select_related('customer').order_by('customer__customer_name')

    data = []
    for book in books:
        data.append({
            "id": book.id,
            "name": book.customer.customer_name,
            "address": book.customer.customer_address,
            "phone": book.customer.customer_phone,
            "gstin": book.customer.customer_gst
        })

    return JsonResponse(data, safe=False)

@login_required
@require_POST
def book_logs_pending(request):
    booklog_id = request.POST["booklog_id"]
    booklog_change = request.POST["booklog_change"]
    booklog_options = request.POST["booklog_options"]
    booklog_description = request.POST["booklog_description"]
    # Scoped to this business - a business can only touch its OWN ledger.
    booklog = get_object_or_404(BookLog, id=booklog_id, parent_book__user=request.user)
    if int(booklog_options) == 0:
        booklog.change_type = 0
        booklog.save()
    else:
        book_logs_new = BookLog(
            parent_book = booklog.parent_book,
            change_type = 3,
            change = round_to_rupee(booklog_change),   # whole-rupee ledger entries
            description = booklog_description
        )
        book_logs_new.save()
    recalculate_book_current_balance(booklog.parent_book)
    return JsonResponse({'status': 'success', 'message': f'Book log ID {booklog_id} processed successfully.'})

@login_required
@require_POST
def book_logs_api_roundoff(request):
    book_id = request.POST["book_id"]
    # Scoped to this business - a business can only round off its OWN book.
    book = get_object_or_404(Book, id=book_id, user=request.user)
    current_balance = book.current_balance
    if current_balance >= -10 and current_balance <= 10:
        roundoff_change = - current_balance
    else:
        return JsonResponse({'status': 'error', 'message': 'Round-off can only be applied for balances between -10 and 10.'})
    booklog = BookLog(
        parent_book = book,
        change_type = 3,
        change = roundoff_change,
        description = "Round-off adjustment"
    )
    booklog.save()
    recalculate_book_current_balance(book)
    return JsonResponse({'status': 'success', 'message': f'Book log ID {booklog.id} Round-off added successfully.'})

@login_required
@require_POST
def book_logs_recalculate(request):
    book_id = request.POST["book_id"]
    # Scoped to this business - a business can only recalculate its OWN book.
    book = get_object_or_404(Book, id=book_id, user=request.user)
    recalculate_book_current_balance(book)
    return JsonResponse({'status': 'success', 'message': f'Book ID {book_id} balance recalculated successfully.'})

@login_required
@require_POST
def book_logs_recalculate_all(request):
    books = Book.objects.filter(user=request.user)
    for book in books:
        recalculate_book_current_balance(book)
    return JsonResponse({'status': 'success', 'message': f'All book balances recalculated successfully.'})