import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'package:flutter/foundation.dart';
import 'package:shared_preferences/shared_preferences.dart';
import '../models/print_job.dart';
import '../screens/queue_screen.dart';

/// Service managing zero-database, device-local order history persistence.
/// Serializes writes so concurrent completion events cannot clobber history.
class OrderHistoryService {
  /// Reactive notifier triggered whenever a new order is completed or recorded locally.
  static final ValueNotifier<int> updatesNotifier = ValueNotifier<int>(0);
  static Future<void> _writeChain = Future<void>.value();
  static Zone? _writeChainZone;
  static int _sessionGeneration = 0;
  static int _historyRefreshGeneration = 0;

  /// Current session generation used to drop in-flight writes after sign-out.
  static int get sessionGeneration => _sessionGeneration;

  /// Current history refresh generation used to drop stale fetches after clearing history.
  static int get historyRefreshGeneration => _historyRefreshGeneration;

  /// Invalidates pending writes from the outgoing vendor session (call on sign-out).
  static int invalidateSession() {
    _sessionGeneration++;
    _historyRefreshGeneration++;
    return _sessionGeneration;
  }

  /// Invalidates pending remote history refreshes without cancelling active print writes.
  static int invalidateHistoryRefresh() {
    _historyRefreshGeneration++;
    return _historyRefreshGeneration;
  }

  /// Returns a filesystem-safe stem for any order ID (prevents path traversal & mismatch).
  static String sanitizeOrderFileName(String orderId) {
    final cleaned = orderId.trim().replaceAll(RegExp(r'[^a-zA-Z0-9_-]'), '_');
    return cleaned.isNotEmpty ? cleaned : 'order';
  }

  static Future<T> _serialized<T>(Future<T> Function() action) {
    final currentZone = Zone.current;
    if (_writeChainZone != currentZone) {
      _writeChainZone = currentZone;
      _writeChain = Future<void>.value();
    }
    final completer = Completer<T>();
    _writeChain = _writeChain.then((_) async {
      try {
        completer.complete(await action());
      } catch (e, st) {
        completer.completeError(e, st);
      }
    });
    return completer.future;
  }

  /// Comparator ordering orders newest-first by parsed paidAt, then timestamp, then orderId.
  static int compareByPaymentTimeDesc(PrintJob a, PrintJob b) {
    final dtA = DateTime.tryParse(a.paidAt ?? '') ?? DateTime.tryParse(a.timestamp);
    final dtB = DateTime.tryParse(b.paidAt ?? '') ?? DateTime.tryParse(b.timestamp);
    if (dtA != null && dtB != null) {
      final cmp = dtB.compareTo(dtA);
      return cmp != 0 ? cmp : b.orderId.compareTo(a.orderId);
    }
    if (dtA != null) return -1;
    if (dtB != null) return 1;
    final tsCmp = b.timestamp.compareTo(a.timestamp);
    return tsCmp != 0 ? tsCmp : b.orderId.compareTo(a.orderId);
  }

  /// Serializes PDF disk caching and ownership registration under the session generation check.
  /// Removes the newly created file if ownership persistence fails.
  static Future<bool> writeCachedPdf({
    required String vendorId,
    required String orderId,
    required File targetFile,
    required Uint8List bytes,
    int? expectedSessionGeneration,
  }) {
    return _serialized(() async {
      if (expectedSessionGeneration != null &&
          expectedSessionGeneration != _sessionGeneration) {
        return false;
      }
      final File tmpFile = File('${targetFile.path}.tmp');
      try {
        tmpFile.writeAsBytesSync(bytes, flush: true);
        final cleanVendorId =
            vendorId.trim().isNotEmpty ? vendorId.trim() : 'default_vendor';
        final safeOrderId = sanitizeOrderFileName(orderId);
        final prefs = await SharedPreferences.getInstance();
        if (expectedSessionGeneration != null &&
            expectedSessionGeneration != _sessionGeneration) {
          if (tmpFile.existsSync()) {
            try {
              tmpFile.deleteSync();
            } catch (_) {}
          }
          return false;
        }
        final key = 'cached_pdf_orders_$cleanVendorId';
        final existing = (prefs.getStringList(key) ?? []).toSet();
        if (existing.add(safeOrderId)) {
          final ok = await prefs.setStringList(key, existing.toList());
          if (!ok) {
            throw StateError('Failed to persist cached PDF ownership record.');
          }
        }
        tmpFile.renameSync(targetFile.path);
        return true;
      } catch (_) {
        if (tmpFile.existsSync()) {
          try {
            tmpFile.deleteSync();
          } catch (_) {}
        }
        return false;
      }
    });
  }

  /// Saves or updates a completed/paid print job in local device storage.
  static Future<void> recordOrder(
    String vendorId,
    PrintJob job, {
    int? expectedSessionGeneration,
  }) {
    return _serialized(() async {
      if (expectedSessionGeneration != null &&
          expectedSessionGeneration != _sessionGeneration) {
        return;
      }
      try {
        final cleanVendorId = vendorId.trim().isNotEmpty
            ? vendorId.trim()
            : (job.vendorId.trim().isNotEmpty ? job.vendorId.trim() : 'default_vendor');
        final prefs = await SharedPreferences.getInstance();
        final key = 'cached_order_history_$cleanVendorId';

        final existingJson = prefs.getString(key);
        List<dynamic> list = [];
        if (existingJson != null && existingJson.isNotEmpty) {
          try {
            final decoded = jsonDecode(existingJson);
            if (decoded is List) list = decoded;
          } catch (e) {
            debugPrint('OrderHistoryService: Corrupt cached history JSON for $cleanVendorId: $e');
          }
        }

        final existingIdx = list.indexWhere(
          (item) => (item is Map) && item['order_id'] == job.orderId,
        );

        final jobMap = job.toJson();
        if (existingIdx >= 0) {
          list[existingIdx] = jobMap;
        } else {
          list.insert(0, jobMap);
        }

        final encoded = jsonEncode(list);
        await prefs.setString(key, encoded);

        try {
          final ordersDir = await getOrdersDirectory();
          final safeVendor = sanitizeOrderFileName(cleanVendorId);
          final historyFile =
              File('${ordersDir.path}/order_history_$safeVendor.json');
          historyFile.writeAsStringSync(encoded, flush: true);
        } catch (e) {
          debugPrint('Warning: Could not mirror history to local file: $e');
        }

        updatesNotifier.value++;
        debugPrint(
            'OrderHistoryService: Successfully recorded order ${job.orderId} in local storage.');
      } catch (e) {
        debugPrint('OrderHistoryService: Error saving order locally: $e');
      }
    });
  }

  /// Persists a batch of print jobs to local storage (SharedPreferences and mirrored file).
  static Future<void> saveAllOrders(
    String vendorId,
    List<PrintJob> jobs, {
    int? expectedHistoryGeneration,
    int? expectedSessionGeneration,
  }) {
    return _serialized(() async {
      if (expectedHistoryGeneration != null &&
          expectedHistoryGeneration != _historyRefreshGeneration) {
        return;
      }
      if (expectedSessionGeneration != null &&
          expectedSessionGeneration != _sessionGeneration) {
        return;
      }
      try {
        final cleanVendorId =
            vendorId.trim().isNotEmpty ? vendorId.trim() : 'default_vendor';
        final prefs = await SharedPreferences.getInstance();
        final key = 'cached_order_history_$cleanVendorId';

        final encoded = jsonEncode(jobs.map((j) => j.toJson()).toList());
        await prefs.setString(key, encoded);

        try {
          final ordersDir = await getOrdersDirectory();
          final safeVendor = sanitizeOrderFileName(cleanVendorId);
          final historyFile =
              File('${ordersDir.path}/order_history_$safeVendor.json');
          historyFile.writeAsStringSync(encoded, flush: true);
        } catch (e) {
          debugPrint('Warning: Could not mirror history batch to local file: $e');
        }
      } catch (e) {
        debugPrint('OrderHistoryService: Error saving orders batch: $e');
      }
    });
  }

  /// Loads locally-persisted order history for a vendor without synthesizing fake
  /// completed entries from arbitrary/cancelled private PDFs on disk.
  static Future<List<PrintJob>> loadLocalOrders(String vendorId) async {
    final cleanVendorId =
        vendorId.trim().isNotEmpty ? vendorId.trim() : 'default_vendor';
    final Map<String, PrintJob> orderMap = {};

    try {
      final prefs = await SharedPreferences.getInstance();
      final localRaw = prefs.getString('cached_order_history_$cleanVendorId');
      if (localRaw != null && localRaw.isNotEmpty) {
        final decoded = jsonDecode(localRaw);
        if (decoded is List) {
          for (final item in decoded) {
            if (item is Map) {
              final job = PrintJob.fromJson(Map<String, dynamic>.from(item));
              orderMap[job.orderId] = job;
            }
          }
        }
      }
    } catch (e) {
      debugPrint('OrderHistoryService: Error reading from prefs: $e');
    }

    try {
      final ordersDir = await getOrdersDirectory();
      final safeVendor = sanitizeOrderFileName(cleanVendorId);
      final historyFile =
          File('${ordersDir.path}/order_history_$safeVendor.json');
      if (historyFile.existsSync()) {
        final content = historyFile.readAsStringSync();
        if (content.isNotEmpty) {
          final decoded = jsonDecode(content);
          if (decoded is List) {
            for (final item in decoded) {
              if (item is Map) {
                final job = PrintJob.fromJson(Map<String, dynamic>.from(item));
                orderMap.putIfAbsent(job.orderId, () => job);
              }
            }
          }
        }
      }
    } catch (e) {
      debugPrint('OrderHistoryService: Error reading from mirrored file: $e');
    }

    final hiddenIds = await getHiddenOrderIds();
    final list = orderMap.values
        .where((job) => !hiddenIds.contains(job.orderId))
        .toList();
    list.sort(compareByPaymentTimeDesc);
    return list;
  }

  /// Returns the set of order IDs that currently have a physical PDF cached on disk.
  static Future<Set<String>> getCachedFileOrderIds(List<PrintJob> jobs) async {
    final Set<String> existingCachedIds = {};
    try {
      final ordersDir = await getOrdersDirectory();
      for (final job in jobs) {
        final safeName = sanitizeOrderFileName(job.orderId);
        final f = File('${ordersDir.path}/$safeName.pdf');
        if (f.existsSync() && !job.autoDeleteAfterPrint) {
          existingCachedIds.add(job.orderId);
        }
      }
    } catch (_) {}
    return existingCachedIds;
  }

  /// SharedPreferences key storing order IDs cleared by the vendor
  static const String hiddenHistoryKey = 'hidden_history_ids';

  /// Returns the set of order IDs that have been cleared/hidden locally by the vendor.
  static Future<Set<String>> getHiddenOrderIds() async {
    try {
      final prefs = await SharedPreferences.getInstance();
      final list = prefs.getStringList(hiddenHistoryKey) ?? [];
      return list.map((id) => id.trim()).where((id) => id.isNotEmpty).toSet();
    } catch (e) {
      debugPrint('OrderHistoryService: Error reading hidden IDs: $e');
      return {};
    }
  }

  /// Appends order IDs to the locally persisted hidden history list in SharedPreferences.
  static Future<void> addHiddenOrderIds(Iterable<String> orderIds) async {
    final validIds = orderIds
        .map((id) => id.trim())
        .where((id) => id.isNotEmpty)
        .toList();
    if (validIds.isEmpty) return;
    try {
      final prefs = await SharedPreferences.getInstance();
      final existing = (prefs.getStringList(hiddenHistoryKey) ?? []).toSet();
      existing.addAll(validIds);
      await prefs.setStringList(hiddenHistoryKey, existing.toList());
      updatesNotifier.value++;
      debugPrint(
          'OrderHistoryService: Persisted ${existing.length} hidden history order IDs.');
    } catch (e) {
      debugPrint('OrderHistoryService: Error saving hidden IDs: $e');
    }
  }

  /// Resets the hidden IDs list in SharedPreferences.
  static Future<void> clearHiddenOrderIds() async {
    try {
      final prefs = await SharedPreferences.getInstance();
      await prefs.remove(hiddenHistoryKey);
    } catch (_) {}
  }

  /// Clears locally-persisted order history and cached PDFs belonging to [vendorId] only.
  /// Advances history refresh generation without invalidating active session print writes.
  static Future<void> clearLocalHistory(String vendorId) {
    invalidateHistoryRefresh();
    return _serialized(() async {
      try {
        final cleanVendorId =
            vendorId.trim().isNotEmpty ? vendorId.trim() : 'default_vendor';
        final prefs = await SharedPreferences.getInstance();

        // Collect order IDs owned by this vendor from BOTH SharedPreferences and mirrored JSON
        final Set<String> vendorOrderIds = {};
        void collectIds(String? rawJson) {
          if (rawJson == null || rawJson.isEmpty) return;
          try {
            final decoded = jsonDecode(rawJson);
            if (decoded is List) {
              for (final item in decoded) {
                if (item is Map && item['order_id'] != null) {
                  vendorOrderIds.add(
                    sanitizeOrderFileName(item['order_id'].toString()),
                  );
                }
              }
            }
          } catch (_) {}
        }

        collectIds(prefs.getString('cached_order_history_$cleanVendorId'));
        final ownedPdfIds = prefs.getStringList('cached_pdf_orders_$cleanVendorId') ?? [];
        for (final id in ownedPdfIds) {
          vendorOrderIds.add(sanitizeOrderFileName(id));
        }
        final ordersDir = await getOrdersDirectory();
        final safeVendor = sanitizeOrderFileName(cleanVendorId);
        final historyFile =
            File('${ordersDir.path}/order_history_$safeVendor.json');
        if (historyFile.existsSync()) {
          try {
            collectIds(historyFile.readAsStringSync());
          } catch (_) {}
        }

        await prefs.remove('cached_order_history_$cleanVendorId');

        try {
          if (historyFile.existsSync()) {
            historyFile.deleteSync();
          }
        } catch (e) {
          debugPrint('Warning: Could not remove mirrored history file: $e');
        }

        final List<String> failedPdfIds = [];
        for (final safeOrderId in vendorOrderIds) {
          final pdfFile = File('${ordersDir.path}/$safeOrderId.pdf');
          if (pdfFile.existsSync()) {
            try {
              pdfFile.deleteSync();
            } catch (_) {
              failedPdfIds.add(safeOrderId);
            }
          }
        }
        if (failedPdfIds.isEmpty) {
          await prefs.remove('cached_pdf_orders_$cleanVendorId');
        } else {
          await prefs.setStringList(
            'cached_pdf_orders_$cleanVendorId',
            failedPdfIds,
          );
        }

        updatesNotifier.value++;
        debugPrint('OrderHistoryService: Cleared local history for $cleanVendorId');
      } catch (e) {
        debugPrint('OrderHistoryService: Error clearing history: $e');
      }
    });
  }
}
