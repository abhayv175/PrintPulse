import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'dart:typed_data';
import 'package:flutter/material.dart';
import 'package:http/http.dart' as http;
import 'package:path_provider/path_provider.dart';
import 'package:pdf/pdf.dart';
import 'package:printing/printing.dart';
import '../config/api_config.dart';
import '../models/print_job.dart';
import '../services/order_history_service.dart';
import '../theme/app_theme.dart';

typedef PrintLayoutExecutor = Future<bool> Function({
  required Uint8List pdfBytes,
  required String name,
  required PdfPageFormat format,
  required bool dynamicLayout,
});

/// Normalizes any download URL replacing localhost, 127.0.0.1, or stale IPs
/// with the active configured host (e.g. jh0yc.aiccloud.online).
String normalizeDownloadUrl(String rawUrl) {
  final trimmed = rawUrl.trim();
  if (trimmed.isEmpty) return '';

  if (trimmed.startsWith('/')) {
    return '${ApiConfig.restBaseUrl}$trimmed';
  }

  var normalized = trimmed;
  normalized = normalized.replaceAll('http://localhost:8000', ApiConfig.restBaseUrl);
  normalized = normalized.replaceAll('http://127.0.0.1:8000', ApiConfig.restBaseUrl);
  normalized = normalized.replaceAll('http://10.0.2.2:8000', ApiConfig.restBaseUrl);
  normalized = normalized.replaceAll('localhost:8000', ApiConfig.baseHost);
  normalized = normalized.replaceAll('127.0.0.1:8000', ApiConfig.baseHost);
  normalized = normalized.replaceAll('10.0.2.2:8000', ApiConfig.baseHost);
  normalized = normalized.replaceAll('localhost', ApiConfig.baseHost);
  normalized = normalized.replaceAll('127.0.0.1', ApiConfig.baseHost);
  normalized = normalized.replaceAll('10.0.2.2', ApiConfig.baseHost);
  normalized = ApiConfig.normalizeLegacyHost(normalized);
  return normalized;
}

/// Resolves the vendor device's local "PrintPulse_Orders" storage directory.
/// In automated test environments (or if platform channel fails), falls back to system temporary directory.
Future<Directory> getOrdersDirectory() async {
  final bool isTestMode = WidgetsBinding.instance.runtimeType.toString().contains('Test') ||
      Platform.environment.containsKey('FLUTTER_TEST');

  if (isTestMode) {
    final tempDir = Directory.systemTemp;
    final ordersDir = Directory('${tempDir.path}/PrintPulse_Orders');
    if (!ordersDir.existsSync()) {
      ordersDir.createSync(recursive: true);
    }
    return ordersDir;
  }

  try {
    final appDir = await getApplicationDocumentsDirectory()
        .timeout(const Duration(seconds: 2));
    final ordersDir = Directory('${appDir.path}/PrintPulse_Orders');
    if (!ordersDir.existsSync()) {
      ordersDir.createSync(recursive: true);
    }
    return ordersDir;
  } catch (e) {
    final tempDir = Directory.systemTemp;
    final ordersDir = Directory('${tempDir.path}/PrintPulse_Orders');
    if (!ordersDir.existsSync()) {
      ordersDir.createSync(recursive: true);
    }
    return ordersDir;
  }
}

/// Hardened "Payment Done & Print" handler for Cash at Counter orders that:
/// 1. Immediately sends confirmation to FastAPI backend via POST /api/orders/{order_id}/confirm-cash.
/// 2. Marks the order as paid locally, triggering notification & status updates.
/// 3. Immediately triggers handlePrintOrder to launch the native Android Print Spooler in one tap.
Future<bool> handleConfirmCashAndPrint(
  BuildContext context,
  PrintJob order, {
  http.Client? httpClient,
  PrintLayoutExecutor? printExecutor,
  void Function(PrintJob paidJob)? onOrderPaid,
}) async {
  final client = httpClient ?? http.Client();
  final bool ownsClient = httpClient == null;

  PrintJob paidJob = order.copyWith(
    status: 'paid',
    paymentStatus: 'PAID',
    paymentMethod: 'cash',
    paidAt: DateTime.now().toIso8601String(),
  );

  try {
    final confirmUri = ApiConfig.confirmCashUri(order.orderId);
    final response = await client.post(
      confirmUri,
      headers: await ApiConfig.authHeaders(
        base: {'Content-Type': 'application/json'},
      ),
      body: jsonEncode({'confirmed_by': 'vendor'}),
    ).timeout(const Duration(seconds: 7));

    if (response.statusCode != 200) {
      if (context.mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(
            content: Text(
              'Could not confirm cash payment (HTTP ${response.statusCode}). Order was not printed.',
            ),
            backgroundColor: AppColors.dangerRed,
            behavior: SnackBarBehavior.floating,
          ),
        );
      }
      return false;
    }

    final dynamic data = jsonDecode(response.body);
    if (data is Map && data['order'] is Map) {
      paidJob = PrintJob.fromJson(Map<String, dynamic>.from(data['order'] as Map));
    } else if (data is Map && data['order_id'] != null) {
      paidJob = PrintJob.fromJson(Map<String, dynamic>.from(data));
    }

    if (onOrderPaid != null) {
      onOrderPaid(paidJob);
    }

    if (!context.mounted) return false;

    return await handlePrintOrder(
      context,
      paidJob,
      httpClient: client,
      printExecutor: printExecutor,
    );
  } catch (e) {
    debugPrint('Error confirming cash order on backend: $e');
    if (context.mounted) {
      ScaffoldMessenger.of(context).showSnackBar(
        const SnackBar(
          content: Text('Network error confirming cash payment. Order was not printed.'),
          backgroundColor: AppColors.dangerRed,
          behavior: SnackBarBehavior.floating,
        ),
      );
    }
    return false;
  } finally {
    if (ownsClient) {
      client.close();
    }
  }
}

/// Hardened Zero-Fee UPI "Verify & Print" handler that:
/// 1. Submits verification approval (or rejection) to POST /api/jobs/{order_id}/verify-payment.
/// 2. Updates order status to PAID and spools the print job ONLY on backend 200 OK.
Future<bool> handleVerifyPaymentAndPrint(
  BuildContext context,
  PrintJob order, {
  bool approved = true,
  http.Client? httpClient,
  PrintLayoutExecutor? printExecutor,
  void Function(PrintJob updatedJob)? onOrderUpdated,
}) async {
  final client = httpClient ?? http.Client();
  final bool ownsClient = httpClient == null;

  PrintJob updatedJob = order.copyWith(
    status: approved ? 'paid' : 'rejected',
    paymentStatus: approved ? 'PAID' : 'REJECTED',
    paidAt: approved ? (order.paidAt ?? DateTime.now().toIso8601String()) : null,
  );

  try {
    final verifyUri = ApiConfig.verifyJobPaymentUri(order.orderId);
    final response = await client.post(
      verifyUri,
      headers: await ApiConfig.authHeaders(
        base: {'Content-Type': 'application/json'},
      ),
      body: jsonEncode({'approved': approved, 'verified_by': 'vendor_app'}),
    ).timeout(const Duration(seconds: 7));

    if (response.statusCode != 200) {
      if (context.mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(
            content: Text(
              'Could not verify payment (HTTP ${response.statusCode}). Please retry.',
            ),
            backgroundColor: AppColors.dangerRed,
            behavior: SnackBarBehavior.floating,
          ),
        );
      }
      return false;
    }

    final dynamic data = jsonDecode(response.body);
    if (data is Map && data['order'] is Map) {
      updatedJob = PrintJob.fromJson(Map<String, dynamic>.from(data['order'] as Map));
    } else if (data is Map && data['order_id'] != null) {
      updatedJob = PrintJob.fromJson(Map<String, dynamic>.from(data));
    }

    if (onOrderUpdated != null) {
      onOrderUpdated(updatedJob);
    }

    if (!approved || !context.mounted) return false;

    return await handlePrintOrder(
      context,
      updatedJob,
      httpClient: client,
      printExecutor: printExecutor,
    );
  } catch (e) {
    debugPrint('Error verifying job payment on backend: $e');
    if (context.mounted) {
      ScaffoldMessenger.of(context).showSnackBar(
        const SnackBar(
          content: Text('Network error verifying payment. Please retry.'),
          backgroundColor: AppColors.dangerRed,
          behavior: SnackBarBehavior.floating,
        ),
      );
    }
    return false;
  } finally {
    if (ownsClient) {
      client.close();
    }
  }
}

/// Hardened "Print Now" handler that:
/// 1. Immediately presents visible loading diagnostic feedback.
/// 2. Verifies order transition to "printing" (halts on 409/410 cancelled/completed).
/// 3. Streams private/auto-delete orders in-memory without persisting to disk.
/// 4. Validates %PDF signature and reverts "printing" -> "paid" on any failure.
Future<bool> handlePrintOrder(
  BuildContext context,
  PrintJob order, {
  http.Client? httpClient,
  PrintLayoutExecutor? printExecutor,
}) async {
  if (!order.isPaid) return false;

  ScaffoldMessenger.of(context).clearSnackBars();
  ScaffoldMessenger.of(context).showSnackBar(
    SnackBar(
      content: Row(
        children: const [
          SizedBox(
            width: 16,
            height: 16,
            child: CircularProgressIndicator(
              strokeWidth: 2,
              valueColor: AlwaysStoppedAnimation<Color>(Colors.white),
            ),
          ),
          SizedBox(width: 12),
          Expanded(
            child: Text(
              'Preparing document for Android Print Spooler...',
              style: TextStyle(fontWeight: FontWeight.w600),
            ),
          ),
        ],
      ),
      backgroundColor: AppColors.primaryPurple,
      behavior: SnackBarBehavior.floating,
      shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(12)),
      duration: const Duration(seconds: 90),
    ),
  );

  final int sessionGen = OrderHistoryService.sessionGeneration;
  final client = httpClient ?? http.Client();
  final bool ownsClient = httpClient == null;
  bool markedPrintingOnServer = false;
  bool attemptedPrintingTransition = false;
  final bool isPrivateOrder = order.autoDeleteAfterPrint || order.isPrivate;

  try {
    // 1b. Transition order status to "printing"; halt if cancelled/completed (409/410)
    try {
      attemptedPrintingTransition = true;
      final statusUri = ApiConfig.updateOrderStatusUri(order.orderId);
      final statusRes = await client.post(
        statusUri,
        headers: {'Content-Type': 'application/json'},
        body: jsonEncode({'status': 'printing'}),
      ).timeout(const Duration(seconds: 4));
      if (statusRes.statusCode == 409 || statusRes.statusCode == 410) {
        attemptedPrintingTransition = false;
        throw Exception('Order is no longer available to print (HTTP ${statusRes.statusCode}).');
      }
      markedPrintingOnServer = statusRes.statusCode == 200;
    } on Exception catch (e) {
      if (e.toString().contains('no longer available to print')) rethrow;
      debugPrint('Failed to broadcast printing status to backend: $e');
    }

    final String cleanOrderId = OrderHistoryService.sanitizeOrderFileName(order.orderId);
    final String jobName = cleanOrderId.toLowerCase().endsWith('.pdf')
        ? cleanOrderId
        : '$cleanOrderId.pdf';

    final ordersDir = await getOrdersDirectory();
    final localPdfFile = File('${ordersDir.path}/$jobName');
    Uint8List? pdfBytes;

    // Check cached file on disk: ensure valid %PDF signature (skip cache if private)
    if (!isPrivateOrder && localPdfFile.existsSync() && localPdfFile.lengthSync() >= 4) {
      final cachedBytes = localPdfFile.readAsBytesSync();
      if (cachedBytes.length >= 4 &&
          cachedBytes[0] == 0x25 &&
          cachedBytes[1] == 0x50 &&
          cachedBytes[2] == 0x44 &&
          cachedBytes[3] == 0x46) {
        pdfBytes = cachedBytes;
      } else {
        try {
          localPdfFile.deleteSync();
        } catch (_) {}
      }
    }

    if (pdfBytes == null || pdfBytes.isEmpty) {
      // Always prefer top-level merged download URL (never documents.first which drops extra docs)
      final String rawDownloadUrl = order.downloadUrl.isNotEmpty
          ? order.downloadUrl
          : ApiConfig.downloadDocumentUri(order.orderId).toString();

      final String normalizedUrl = normalizeDownloadUrl(rawDownloadUrl);
      final Uri targetUri = Uri.parse(normalizedUrl);
      final expectedHost = Uri.parse(ApiConfig.restBaseUrl).host.toLowerCase();
      final Uri safeUri = (targetUri.host.isNotEmpty &&
              targetUri.host.toLowerCase() == expectedHost)
          ? targetUri
          : ApiConfig.downloadDocumentUri(order.orderId);

      final response =
          await client.get(safeUri).timeout(const Duration(seconds: 90));

      if (response.statusCode != 200) {
        throw Exception('Document download failed (HTTP ${response.statusCode}).');
      }

      final Uint8List downloadedBytes = response.bodyBytes;
      if (downloadedBytes.isEmpty) {
        throw Exception('Downloaded document is empty.');
      }

      if (downloadedBytes.length < 4 ||
          downloadedBytes[0] != 0x25 ||
          downloadedBytes[1] != 0x50 ||
          downloadedBytes[2] != 0x44 ||
          downloadedBytes[3] != 0x46) {
        throw Exception('Server returned an invalid PDF document.');
      }

      // Only persist to disk when privacy auto-delete is disabled
      if (!isPrivateOrder) {
        await OrderHistoryService.writeCachedPdf(
          vendorId: order.vendorId,
          orderId: cleanOrderId,
          targetFile: localPdfFile,
          bytes: downloadedBytes,
          expectedSessionGeneration: sessionGen,
        );
      }

      pdfBytes = downloadedBytes;
    }

    if (pdfBytes.isEmpty) {
      throw Exception('PDF payload is empty (0 bytes).');
    }

    final Uint8List finalPdfBytes = pdfBytes;
    final bool isLandscape = order.isLandscape;
    final PdfPageFormat pageFormat =
        isLandscape ? PdfPageFormat.a4.landscape : PdfPageFormat.a4;

    final bool printed;
    if (printExecutor != null) {
      printed = await printExecutor(
        pdfBytes: finalPdfBytes,
        name: jobName,
        format: pageFormat,
        dynamicLayout: false,
      );
    } else {
      printed = await Printing.layoutPdf(
        name: jobName,
        format: pageFormat,
        dynamicLayout: false,
        onLayout: (PdfPageFormat format) async => finalPdfBytes,
      );
    }

    if (printed) {
      try {
        final statusUri = ApiConfig.updateOrderStatusUri(order.orderId);
        await client.post(
          statusUri,
          headers: {'Content-Type': 'application/json'},
          body: jsonEncode({'status': 'completed'}),
        ).timeout(const Duration(seconds: 4));
      } catch (e) {
        debugPrint('Failed to broadcast completed status to backend: $e');
      }

      final completedJob = order.copyWith(
        status: 'completed',
        paymentStatus: 'COMPLETED',
        paidAt: order.paidAt ?? DateTime.now().toIso8601String(),
      );
      unawaited(
        OrderHistoryService.recordOrder(
          order.vendorId,
          completedJob,
          expectedSessionGeneration: sessionGen,
        ),
      );

      if (isPrivateOrder && localPdfFile.existsSync()) {
        try {
          localPdfFile.deleteSync();
        } catch (e) {
          debugPrint('Error deleting local PDF on auto-delete request: $e');
        }
      }
    } else if (markedPrintingOnServer || attemptedPrintingTransition) {
      try {
        final statusUri = ApiConfig.updateOrderStatusUri(order.orderId);
        await client.post(
          statusUri,
          headers: {'Content-Type': 'application/json'},
          body: jsonEncode({'status': 'paid'}),
        ).timeout(const Duration(seconds: 4));
      } catch (e) {
        debugPrint('Failed to reset status to paid on backend: $e');
      }
    }

    if (context.mounted) {
      ScaffoldMessenger.of(context).clearSnackBars();
    }

    return printed;
  } catch (e) {
    if (markedPrintingOnServer || attemptedPrintingTransition) {
      try {
        final statusUri = ApiConfig.updateOrderStatusUri(order.orderId);
        await client.post(
          statusUri,
          headers: {'Content-Type': 'application/json'},
          body: jsonEncode({'status': 'paid'}),
        ).timeout(const Duration(seconds: 4));
      } catch (_) {}
    }
    if (context.mounted) {
      ScaffoldMessenger.of(context).clearSnackBars();
      ScaffoldMessenger.of(context).showSnackBar(
        SnackBar(
          content: Row(
            children: [
              const Icon(Icons.error_outline_rounded,
                  color: Colors.white, size: 20),
              const SizedBox(width: 10),
              Expanded(
                child: Text(
                  'Print Error: ${e.toString().replaceFirst('Exception: ', '')}',
                  style: const TextStyle(fontWeight: FontWeight.w600),
                ),
              ),
            ],
          ),
          backgroundColor: AppColors.dangerRed,
          behavior: SnackBarBehavior.floating,
          shape:
              RoundedRectangleBorder(borderRadius: BorderRadius.circular(12)),
          duration: const Duration(seconds: 6),
        ),
      );
    }
    return false;
  } finally {
    if (isPrivateOrder) {
      try {
        final ordersDir = await getOrdersDirectory();
        final cleanId = OrderHistoryService.sanitizeOrderFileName(order.orderId);
        final leftover = File('${ordersDir.path}/$cleanId.pdf');
        if (leftover.existsSync()) {
          leftover.deleteSync();
        }
      } catch (_) {}
    }
    if (ownsClient) {
      client.close();
    }
  }
}
