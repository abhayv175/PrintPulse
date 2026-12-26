import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'package:shared_preferences/shared_preferences.dart';
import 'google_auth_config.dart';

class ApiConfig {
  /// Default compiled live cloud backend host, overridable via --dart-define=HOST_IP
  static const String defaultHostIp =
      String.fromEnvironment('HOST_IP', defaultValue: 'jh0yc.aiccloud.online');

  static String _activeHostIp = defaultHostIp;

  /// Active IP address or domain pointing to the backend serving machine.
  static String get hostIp => _activeHostIp;

  /// Updates the active host address at runtime.
  static set hostIp(String ip) {
    final clean = ip.trim();
    if (clean.isNotEmpty) {
      _activeHostIp = clean;
    }
  }

  static String get baseHost {
    final clean = _activeHostIp
        .replaceFirst(RegExp(r'^https?://'), '')
        .replaceFirst(RegExp(r'/.*$'), '');
    if (clean.contains(':')) return clean;
    if (clean.contains('.')) {
      final isIp = RegExp(r'^\d+\.\d+\.\d+\.\d+$').hasMatch(clean);
      if (isIp) {
        return '$clean:8000';
      }
      return clean;
    }
    return '$clean:8000';
  }

  static bool get isSecure {
    if (_activeHostIp.startsWith('https://')) return true;
    final hostOnly = baseHost.split(':').first;
    return !RegExp(r'^\d+\.\d+\.\d+\.\d+$').hasMatch(hostOnly) &&
        hostOnly != 'localhost' &&
        hostOnly != '127.0.0.1';
  }

  static String get restBaseUrl =>
      isSecure ? 'https://$baseHost' : 'http://$baseHost';
  static String get webSocketUrl =>
      isSecure ? 'wss://$baseHost' : 'ws://$baseHost';

  static final RegExp _legacyUrlPrefixPattern =
      RegExp(r'https?://(192\.168\.\d+\.\d+|localhost|127\.0\.0\.1|10\.0\.2\.2)(:\d+)?');
  static final RegExp _legacyHostWithPortPattern =
      RegExp(r'(192\.168\.\d+\.\d+|localhost|127\.0\.0\.1|10\.0\.2\.2)(:\d+)?');

  static String _seg(String value) => Uri.encodeComponent(value);

  /// Builds HTTP headers with Authorization: Bearer when a vendor session token is stored
  /// and the target endpoint uses HTTPS (never sends bearer tokens over cleartext HTTP).
  static Future<Map<String, String>> authHeaders({
    Map<String, String>? base,
    Uri? targetUri,
  }) async {
    final headers = <String, String>{...?base};
    final bool useHttps = targetUri != null
        ? targetUri.scheme.toLowerCase() == 'https'
        : isSecure;
    if (!useHttps) {
      return headers;
    }
    try {
      final prefs = await SharedPreferences.getInstance();
      final token = prefs.getString('session_token')?.trim() ?? '';
      if (token.isNotEmpty) {
        headers['Authorization'] = 'Bearer $token';
      }
    } catch (_) {}
    return headers;
  }

  /// Returns true when [value] targets a local/stale origin (scheme, host, or port)
  /// different from the active backend origin.
  static bool hasOutdatedLocalHost(String value) {
    if (value.isEmpty) return false;
    final hasScheme = value.contains('://');
    final parsed = Uri.tryParse(hasScheme ? value : 'http://$value');
    final host = (parsed?.host ?? value).toLowerCase();
    final isLocalHost = host == 'localhost' ||
        host == '127.0.0.1' ||
        host == '10.0.2.2' ||
        host.startsWith('192.168.');
    if (!isLocalHost) return false;

    final base = Uri.parse(restBaseUrl);
    final activeHost = base.host.toLowerCase();
    if (host != activeHost) return true;
    if (parsed == null) return false;

    final basePort = base.hasPort
        ? base.port
        : (base.scheme == 'https' ? 443 : 80);
    if (!hasScheme) {
      return parsed.hasPort && parsed.port != basePort;
    }

    final parsedPort = parsed.hasPort
        ? parsed.port
        : (parsed.scheme == 'https' ? 443 : 80);
    return parsed.scheme.toLowerCase() != base.scheme.toLowerCase() ||
        parsedPort != basePort;
  }

  /// Replaces outdated local/stale host references with the active cloud host.
  static String normalizeLegacyHost(String value) {
    if (value.isEmpty || !hasOutdatedLocalHost(value)) return value;
    final parsed = Uri.tryParse(value);
    if (parsed != null && parsed.hasScheme && parsed.host.isNotEmpty) {
      final base = Uri.parse(restBaseUrl);
      return Uri(
        scheme: base.scheme,
        userInfo: parsed.userInfo,
        host: base.host,
        port: base.hasPort ? base.port : null,
        path: parsed.path,
        query: parsed.hasQuery ? parsed.query : null,
        fragment: parsed.hasFragment ? parsed.fragment : null,
      ).toString();
    }
    var result = value.replaceAll(_legacyUrlPrefixPattern, restBaseUrl);
    result = result.replaceAll(_legacyHostWithPortPattern, baseHost);
    return result;
  }

  /// Performs an autonomous LAN UDP broadcast discovery on port 8002
  /// to locate the active PrintPulse server without manual IP entry.
  static Future<String?> discoverServerIp({
    int timeoutMs = 1500,
    int port = 8002,
  }) async {
    RawDatagramSocket? socket;
    try {
      socket = await RawDatagramSocket.bind(InternetAddress.anyIPv4, 0);
      socket.broadcastEnabled = true;

      final completer = Completer<String?>();
      final payload = utf8.encode('PRINT_PULSE_DISCOVER');

      socket.send(payload, InternetAddress('255.255.255.255'), port);

      final sub = socket.listen((RawSocketEvent event) {
        if (event == RawSocketEvent.read) {
          final datagram = socket?.receive();
          if (datagram != null) {
            try {
              final raw = utf8.decode(datagram.data);
              final map = jsonDecode(raw);
              if (map is Map && map['service'] == 'printpulse' && map['ip'] != null) {
                final discoveredIp = map['ip'].toString().trim();
                final parsedAddr = InternetAddress.tryParse(discoveredIp);
                if (parsedAddr != null &&
                    parsedAddr.type == InternetAddressType.IPv4 &&
                    !completer.isCompleted) {
                  hostIp = parsedAddr.address;
                  completer.complete(parsedAddr.address);
                }
              }
            } catch (_) {}
          }
        }
      });

      final timer = Timer(Duration(milliseconds: timeoutMs), () {
        if (!completer.isCompleted) {
          completer.complete(null);
        }
      });

      try {
        return await completer.future;
      } finally {
        timer.cancel();
        await sub.cancel();
      }
    } catch (_) {
      return null;
    } finally {
      socket?.close();
    }
  }

  static const String _cliGoogleWebClientId =
      String.fromEnvironment('GOOGLE_WEB_CLIENT_ID', defaultValue: '');

  /// Google Web Client ID used as serverClientId for Google Sign-In v7+
  static String get googleWebClientId {
    if (_cliGoogleWebClientId.isNotEmpty) {
      return _cliGoogleWebClientId;
    }
    return GoogleAuthConfig.clientId;
  }

  // Auth Endpoint
  static Uri get authGoogleUri => Uri.parse('$restBaseUrl/api/auth/google');
  static Uri get vendorAuthGoogleUri =>
      Uri.parse('$restBaseUrl/api/vendor/auth/google');

  // Cancel Order Endpoint
  static Uri cancelOrderUri(String orderId) =>
      Uri.parse('$restBaseUrl/api/documents/orders/${_seg(orderId)}/cancel');

  // Pre-processed Print-Ready PDF & Download Endpoints
  static Uri printReadyDocumentUri(String orderId) =>
      Uri.parse('$restBaseUrl/api/documents/${_seg(orderId)}/print-ready');

  static Uri downloadDocumentUri(String orderId) =>
      Uri.parse('$restBaseUrl/api/documents/${_seg(orderId)}/download');

  // Vendor Active Orders List
  static Uri vendorOrdersUri(String vendorId) =>
      Uri.parse('$restBaseUrl/api/orders/vendor/${_seg(vendorId)}');

  // Vendor Completed Orders History
  static Uri vendorHistoryUri(String vendorId) =>
      Uri.parse('$restBaseUrl/api/vendor/${_seg(vendorId)}/history');

  static Uri deleteVendorHistoryUri(String vendorId) =>
      Uri.parse('$restBaseUrl/api/vendor/${_seg(vendorId)}/history');

  static Uri orderHistoryUri({String? vendorId, String? status = 'completed'}) {
    final query = <String, String>{};
    if (status != null && status.isNotEmpty) query['status'] = status;
    if (vendorId != null && vendorId.isNotEmpty) query['vendor_id'] = vendorId;
    final queryString = query.entries
        .map((e) => '${e.key}=${Uri.encodeComponent(e.value)}')
        .join('&');
    final suffix = queryString.isNotEmpty ? '?$queryString' : '';
    return Uri.parse('$restBaseUrl/api/orders$suffix');
  }

  // Payment Verification Endpoint (Manual Approval Fallback)
  static Uri verifyPaymentUri(String orderId) =>
      Uri.parse('$restBaseUrl/api/orders/${_seg(orderId)}/verify-payment');

  static Uri rejectOrderPaymentUri(String orderId) =>
      Uri.parse('$restBaseUrl/api/orders/${_seg(orderId)}/reject');

  // Zero-Fee UPI & Job Payment Endpoints
  static Uri jobPaymentInfoUri(String jobId) =>
      Uri.parse('$restBaseUrl/api/jobs/${_seg(jobId)}/payment-info');

  static Uri claimPaidJobUri(String jobId) =>
      Uri.parse('$restBaseUrl/api/jobs/${_seg(jobId)}/claim-paid');

  static Uri verifyJobPaymentUri(String jobId) =>
      Uri.parse('$restBaseUrl/api/jobs/${_seg(jobId)}/verify-payment');

  static Uri patchVendorUpiUri(String vendorId) =>
      Uri.parse('$restBaseUrl/api/vendors/${_seg(vendorId)}/upi');

  static Uri onboardVendorUri(String vendorId) =>
      Uri.parse('$restBaseUrl/api/vendors/${_seg(vendorId)}/onboard');

  // Cash Payment Endpoints
  static Uri selectCashUri(String orderId) =>
      Uri.parse('$restBaseUrl/api/orders/${_seg(orderId)}/select-cash');

  static Uri confirmCashUri(String orderId) =>
      Uri.parse('$restBaseUrl/api/orders/${_seg(orderId)}/confirm-cash');

  // Order Status Lifecycle Update Endpoint
  static Uri updateOrderStatusUri(String orderId) =>
      Uri.parse('$restBaseUrl/api/orders/${_seg(orderId)}/status');

  // Vendor Profile & UPI VPA Endpoints
  static Uri vendorProfileUri(String vendorId) =>
      Uri.parse('$restBaseUrl/api/vendor/${_seg(vendorId)}/profile');

  static Uri updateVendorUpiUri(String vendorId) =>
      Uri.parse('$restBaseUrl/api/vendor/${_seg(vendorId)}/upi');

  // Vendor Pricing & Stats Endpoints
  static Uri vendorPricingUri(String vendorId) =>
      Uri.parse('$restBaseUrl/api/vendor/${_seg(vendorId)}/pricing');

  static Uri vendorStatsUri(String vendorId) =>
      Uri.parse('$restBaseUrl/api/vendor/${_seg(vendorId)}/stats');

  // WebSocket URL for Vendor
  static String vendorWebSocketUrl(String vendorId) =>
      '$webSocketUrl/ws/vendor/${_seg(vendorId)}';

  // Customer Shop Web Portal URL
  static String customerShopUrl(String vendorId) =>
      '$restBaseUrl/shop/${_seg(vendorId)}';
}
