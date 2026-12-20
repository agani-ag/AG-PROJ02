# Django imports
from django.urls import path, include

# Local imports
from .views import (
    asset, auth, bank_details, books, customers,
    expense_tracker, features, graphs, invoices,
    inventory, products, profile,
    purchases, quotation, reports, vendor_purchase,
    views, insights, employee, presence, syncup_callback, telegram_ui,
    surveys, notice,
)

urlpatterns = [
    # Landing Page
    path('', views.landing_page, name='landing_page'),

    # Putting the console's notice away for this session (see partials/notice.html).
    path('notice/close', notice.close, name='notice_close'),

    # Authentication URLs
    path('login', auth.login_view, name='login_view'),
    path('logout', auth.logout_view, name='logout_view'),
    path('accounts/', include('django.contrib.auth.urls')),
    path('api/passkey-auth', auth.passkey_auth, name='passkey_auth'),

    # SyncUp posts Approve / Reject answers here (signed; see syncup_messages.py)
    path('syncup/callback', syncup_callback.syncup_callback, name='syncup_callback'),

    # The Telegram button on a report page (Overdue / Cheque leafs / Collection calendar)
    path('telegram/report/<str:report>', telegram_ui.report_settings,
         name='telegram_report_settings'),
    path('telegram/report/<str:report>/send', telegram_ui.report_send_now,
         name='telegram_report_send'),
    path('telegram/login-alerts', telegram_ui.login_alerts_save, name='telegram_login_alerts'),

    # Real-time active-device presence (heartbeat)
    path('presence/ping', presence.presence_ping, name='presence_ping'),
    path('presence/list', presence.presence_list, name='presence_list'),
    path('presence/leave', presence.presence_leave, name='presence_leave'),
    # One line put on every screen this person is signed in on (see presence.py).
    path('presence/say', presence.presence_say, name='presence_say'),

    # Profile URLs
    path('profile', profile.user_profile, name='user_profile'),
    path('profile/edit', profile.user_profile_edit, name='user_profile_edit'),
    path('profile/change-password', profile.change_password, name='change_password'),
    # Sending mail from the business's own Gmail: save the App Password, then prove it works.
    path('profile/mail/password', profile.mail_password, name='mail_password'),
    path('profile/mail/verify', profile.mail_verify, name='mail_verify'),
    path('profile/mail/bcc', profile.mail_bcc, name='mail_bcc'),

    # Employee (mobile field-staff) management
    path('employees', employee.employees, name='employees'),
    path('employees/add', employee.employee_add, name='employee_add'),
    path('employees/export', employee.employees_export, name='employees_export'),
    path('employees/add-shared', employee.employee_add_shared, name='employee_add_shared'),
    path('employees/employee-lookup', employee.employee_share_lookup, name='employee_share_lookup'),
    path('employees/edit/<int:posting_id>', employee.employee_edit, name='employee_edit'),
    path('employees/<int:posting_id>/delete', employee.employee_delete, name='employee_delete'),
    path('employees/<int:posting_id>/invoices', employee.employee_invoices, name='employee_invoices'),
    path('employees/<int:posting_id>/invoices/pick', employee.employee_invoices_pick, name='employee_invoices_pick'),
    path('employees/<int:posting_id>/invoices/assign-bulk', employee.employee_assign_bulk, name='employee_assign_bulk'),
    path('employees/<int:posting_id>/salary', employee.employee_salary, name='employee_salary'),
    path('employees/<int:posting_id>/attendance/mark', employee.attendance_mark, name='attendance_mark'),
    path('employees/<int:posting_id>/attendance/mark-all', employee.attendance_mark_all, name='attendance_mark_all'),
    path('employees/<int:posting_id>/attendance/mark-bulk', employee.attendance_mark_bulk, name='attendance_mark_bulk'),
    path('employees/<int:posting_id>/incentives', employee.employee_incentives, name='employee_incentives'),
    path('incentives/<int:pk>/toggle-paid', employee.incentive_toggle_paid, name='incentive_toggle_paid'),
    path('incentives/<int:pk>/delete', employee.incentive_delete, name='incentive_delete'),

    # Invoice URLs
    path('invoices', invoices.invoices, name='invoices'),
    path('invoices/ajax', invoices.invoices_ajax, name='invoices_ajax'),
    path('invoices/new', invoices.invoice_create, name='invoice_create'),
    path('invoice/<int:invoice_id>/', invoices.invoice_viewer, name='invoice_viewer'),
    path('invoice/<int:invoice_id>/json/save', invoices.invoice_json_save, name='invoice_json_save'),
    path('invoice/<int:invoice_id>/json/restore', invoices.invoice_json_restore, name='invoice_json_restore'),
    path('invoices/delete', invoices.invoice_delete, name='invoice_delete'),
    path('invoices/push-to-books/<int:invoice_id>', invoices.invoice_push_to_books, name='invoice_push_to_books'),
    path('api/customer-invoice-filter/', invoices.customerInvoiceFilter, name='customer_invoice_filter'),
    # Business-smart insights (point-of-billing intelligence)
    path('api/customer-insights/', insights.customer_insights, name='customer_insights'),
    path('api/today-summary/', insights.today_summary, name='today_summary'),
    path('invoices/<int:invoice_id>/assign-employee', invoices.invoice_assign_employee, name='invoice_assign_employee'),
    # Mailing the invoice to the customer (it goes by itself when made; this is "send again").
    path('invoices/<int:invoice_id>/mail', invoices.invoice_mail_send, name='invoice_mail_send'),
    path('invoices/<int:invoice_id>/mail/status', invoices.invoice_mail_status, name='invoice_mail_status'),

    # Quotation URLs
    path('quotations/', quotation.quotations, name='quotations'),
    path('quotations/ajax/', quotation.quotations_ajax, name='quotations_ajax'),
    path('quotations/new/', quotation.quotation_create, name='quotation_create'),
    path('quotation/<int:quotation_id>/', quotation.quotation_viewer, name='quotation_viewer'),
    path('quotation/edit/<int:quotation_id>', quotation.quotation_edit, name='quotation_edit'),
    path('quotation/delete/<int:quotation_id>', quotation.quotation_delete, name='quotation_delete'),
    path('quotation/convert/<int:quotation_id>', quotation.quotation_convert_to_invoice, name='quotation_convert_to_invoice'),
    path('quotation/reconvert/<int:quotation_id>', quotation.quotation_reconvert_to_invoice, name='quotation_reconvert_to_invoice'),
    path('invoice/to-quotation/<int:invoice_id>', quotation.invoice_to_quotation, name='invoice_to_quotation'),
    path('quotation/approve/<int:quotation_id>', quotation.quotation_approve, name='quotation_approve'),
    path('quotation/resync/<int:quotation_id>', quotation.quotation_resync_prices, name='quotation_resync_prices'),
    path('quotation/update-customer/<int:quotation_id>', quotation.quotation_update_customer, name='quotation_update_customer'),

    # Customer URLs
    path('customers', customers.customers, name='customers'),
    path('customers/export', customers.customers_export, name='customers_export'),
    path('customers/add', customers.customer_add, name='customer_add'),
    path('customers/edit/<int:customer_id>', customers.customer_edit, name='customer_edit'),
    path('customers/delete', customers.customer_delete, name='customer_delete'),
    path('customersjson', customers.customersjson, name='customersjson'),
    path('customers/collection-calendar', customers.customers_collection_calendar, name='customers_collection_calendar'),
    # API Endpoints
    path('customers/api/is_mobile_user', customers.customer_is_mobile_user, name='customer_is_mobile_user'),
    path('customers/api/collection-day/update', customers.customer_collection_day_update, name='customer_collection_day_update'),

    # Book URLs
    path('books', books.books, name='books'),
    path('books/export', books.books_export, name='books_export'),
    path('books/<int:book_id>', books.book_logs, name='book_logs'),
    path('books/<int:book_id>/addupdate', books.book_logs_add, name='book_logs_add'),
    path('books/<int:book_id>/sheet', books.book_logs_sheet, name='book_logs_sheet'),
    path('books/<int:book_id>/sheet/save', books.book_logs_sheet_save, name='book_logs_sheet_save'),
    path('book/del/<int:booklog_id>', books.book_logs_del, name='book_logs_del'),
    # Full Book Logs View
    path('books/full', books.book_logs_full, name='book_logs_full'),
    path('books/full/export', books.book_logs_full_export, name='book_logs_full_export'),
    path('books/full/ajax', books.book_logs_full_ajax, name='book_logs_full_ajax'),
    path('books/fulladdupdate', books.book_logs_full_add, name='book_logs_full_add'),
    # API Endpoints
    path('books/api/active', books.book_logs_api_active, name='book_logs_api_active'),
    path('customer/book/filter/', books.customerBookFilter, name='customer_book_filter'),
    path('customer/book/pending-logs', books.book_logs_pending, name='book_logs_pending'),
    path('books/api/roundoff', books.book_logs_api_roundoff, name='book_logs_api_roundoff'),
    path('books/api/recalculate', books.book_logs_recalculate, name='book_logs_api_recalculate'),
    path('books/api/recalculate-all', books.book_logs_recalculate_all, name='book_logs_api_recalculate_all'),

    # Product URLs
    path('products', products.products, name='products'),
    path('products/export', products.products_export, name='products_export'),
    path('products/aggrid', products.products_aggrid, name='products_aggrid'),
    path('products/add', products.product_add, name='product_add'),
    path('products/edit/<int:product_id>', products.product_edit, name='product_edit'),
    path('products/delete', products.product_delete, name='product_delete'),
    path('productsjson', products.productsjson, name='productsjson'),
    # Product Category URLs
    path('product-categories', products.product_category_list, name='product_category_list'),
    path('product-categories/save', products.product_category_save, name='product_category_save'),
    path('product-categories/delete/<int:pk>', products.product_category_delete, name='product_category_delete'),
    # API Endpoints
    path('products/api/aggrid-update', products.product_aggrid_update, name='product_aggrid_update'),

    # Inventory URLs
    path('inventory', inventory.inventory, name='inventory'),
    path('inventory/export', inventory.inventory_export, name='inventory_export'),
    path('inventory/<int:inventory_id>', inventory.inventory_logs, name='inventory_logs'),
    path('inventory/<int:inventory_id>/addupdate', inventory.inventory_logs_add, name='inventory_logs_add'),
    path('inventory/del/<int:inventorylog_id>', inventory.inventory_logs_del, name='inventory_logs_del'),
    path('inventory/logs', inventory.inventory_logs_full, name='inventory_logs_full'),
    path('inventory/logs/export', inventory.inventory_logs_full_export, name='inventory_logs_full_export'),
    # API Endpoints
    path('inventory/api/stock-alert-level/add', inventory.invertory_stock_alert_update, name='invertory_stock_alert_update'),
    path('inventory/logs/ajax/', inventory.inventory_logs_ajax, name='inventory_logs_ajax'),
    path('inventory/chart/trend/', inventory.inventory_trend_chart, name='inventory_trend_chart'),
    path('inventory/chart/product/', inventory.inventory_product_chart, name='inventory_product_chart'),

    # Purchase URLs
    path('purchases_logs', purchases.purchases_logs, name='purchases_logs'),
    path('purchases_logs/export', purchases.purchases_logs_export, name='purchases_logs_export'),
    path('purchases_logs/add', purchases.purchases_logs_add, name='purchases_logs_add'),
    path('purchases_logs/delete/<int:pid>', purchases.purchases_logs_delete, name='purchases_logs_delete'),
    # Overdue Purchases
    path('purchases_logs/overdue', purchases.purchases_logs_overdue, name='purchases_logs_overdue'),
    path('purchases_logs/overdue/api', purchases.purchases_logs_overdue_api, name='purchases_logs_overdue_api'),

    # Vendor Purchase URLs
    path('purchases/vendors', vendor_purchase.vendors_purchase, name='vendors_purchase'),
    path('purchases/vendors/export', vendor_purchase.vendors_purchase_export, name='vendors_purchase_export'),
    path('purchases/vendor/add', vendor_purchase.vendor_purchase_add, name='vendor_purchase_add'),
    path('purchases/vendor/edit/<int:vendor_purchase_id>', vendor_purchase.vendor_purchase_edit, name='vendor_purchase_edit'),
    path('purchases/vendor/delete', vendor_purchase.vendor_purchase_delete, name='vendor_purchase_delete'),
    path('purchases/vendor/logs/<int:vendor_purchase_id>', vendor_purchase.purchases_vendor_logs, name='purchases_vendor_logs'),
    path('purchases/vendor/logs/<int:vendor_purchase_id>/sheet', vendor_purchase.purchases_vendor_sheet, name='purchases_vendor_sheet'),
    path('purchases/vendor/logs/<int:vendor_purchase_id>/sheet/save', vendor_purchase.purchases_vendor_sheet_save, name='purchases_vendor_sheet_save'),
    # API Endpoints
    path('purchases/vendor/filter/', vendor_purchase.vendorPurchaseFilter, name='vendor_purchase_filter'),
    path('purchases/vendor/logs/add/', vendor_purchase.purchases_logs_add_api, name='purchases_logs_add_api'),
    
    # Expense Tracker URLs
    path('expensetracker', expense_tracker.expense_tracker, name='expense_tracker'),
    path('expensetracker/export', expense_tracker.expense_tracker_export, name='expense_tracker_export'),
    path('expensetracker/add', expense_tracker.expense_tracker_add, name='expense_tracker_add'),
    path('expensetracker/delete/<int:expense_id>', expense_tracker.expense_tracker_delete, name='expense_tracker_delete'),

    # Asset URLs
    path('assets', asset.assets, name='assets'),
    path('assets/export', asset.assets_export, name='assets_export'),
    path('asset/add', asset.asset_add, name='asset_add'),
    path('asset/edit/<int:asset_id>', asset.asset_edit, name='asset_edit'),
    path('asset/delete/<int:asset_id>', asset.asset_delete, name='asset_delete'),
    # Asset Log URLs
    path('asset/log/<int:asset_id>', asset.asset_log, name='asset_log'),
    path('asset/log/<int:asset_id>/export', asset.asset_log_export, name='asset_log_export'),
    path('asset/log/add/<int:asset_id>', asset.asset_log_add, name='asset_log_add'),
    path('asset/log/delete/<int:log_id>', asset.asset_log_delete, name='asset_log_delete'),

    # Bank Details URLs
    # Customer Surveys
    path('surveys', surveys.surveys, name='surveys'),
    path('surveys/new', surveys.survey_new, name='survey_new'),
    path('surveys/<int:pk>/edit', surveys.survey_edit, name='survey_edit'),
    path('surveys/<int:pk>/activate', surveys.survey_activate, name='survey_activate'),
    path('surveys/<int:pk>/close', surveys.survey_close, name='survey_close'),
    path('surveys/<int:pk>/duplicate', surveys.survey_duplicate, name='survey_duplicate'),
    path('surveys/<int:pk>/delete', surveys.survey_delete, name='survey_delete'),
    path('surveys/<int:pk>/results', surveys.survey_results, name='survey_results'),
    path('surveys/<int:pk>/respond', surveys.survey_respond, name='survey_respond'),
    path('surveys/<int:pk>/export', surveys.survey_export, name='survey_export'),

    path('bank_details', bank_details.bank_details, name='bank_details'),
    path('bank_details/add', bank_details.bank_details_add, name='bank_details_add'),
    path('bank_details/edit/<int:pk>', bank_details.bank_details_edit, name='bank_details_edit'),
    path('bank_details/delete/<int:pk>', bank_details.bank_details_delete, name='bank_details_delete'),
    # Cheque Leaf URLs
    path('cheque_leafs', bank_details.cheque_leafs, name='cheque_leafs'),
    path('cheque_leaf/add', bank_details.cheque_leaf_add, name='cheque_leaf_add'),
    path('cheque_leaf/edit/<int:pk>', bank_details.cheque_leaf_edit, name='cheque_leaf_edit'),
    path('cheque_leaf/delete/<int:pk>', bank_details.cheque_leaf_delete, name='cheque_leaf_delete'),

    # Features URLs
    path('download/sqlite', features.download_sqlite, name='download_sqlite'),

    # Reports URLs
    path('reports/overdue', reports.overdue_report, name='overdue_report'),
    path('reports/bi-dashboard', reports.bi_dashboard, name='bi_dashboard'),
    path('reports/ar-aging', reports.ar_aging_report, name='ar_aging_report'),
    path('reports/transactions', reports.transaction_report, name='transaction_report'),
    path('reports/credit-aging', reports.credit_aging_report, name='credit_aging_report'),
    path('reports/customer-analysis', reports.customer_analysis, name='customer_analysis'),
    path('reports/inventory-dashboard', reports.inventory_dashboard, name='inventory_dashboard'),
    path('reports/inventory-margin', reports.inventory_margin_report, name='inventory_margin_report'),
    path('reports/inventory-transactions', reports.inventory_transaction_report, name='inventory_transaction_report'),

    # Graphs and Analytics URLs
    path('graphs/customer', graphs.customer_graph, name='customer_graph'),
    path('graphs/dashboard', graphs.sales_dashboard, name='sales_dashboard'),
    path('graphs/division-category-sales', graphs.division_category_sales, name='division_category_sales'),
    path('graphs/books', graphs.customer_books_graph, name='customer_books_graph'),
    path('graphs/expense-tracker', graphs.expense_tracker_graph, name='expense_tracker_graph'),
    path('graphs/customer-location-map', graphs.customer_location_map, name='customer_location_map'),
    
]