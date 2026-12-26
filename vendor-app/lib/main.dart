import 'dart:ui';
import 'package:firebase_core/firebase_core.dart';
import 'package:firebase_messaging/firebase_messaging.dart';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'config/api_config.dart';
import 'screens/auth_screen.dart';
import 'screens/dashboard_screen.dart';
import 'services/notification_service.dart';
import 'theme/app_theme.dart';
import 'theme/theme_controller.dart';

/// Global notifiers holding the currently authenticated vendor session.
/// Enables declarative, clean root-level auth transitions with zero orphaned dependents.
final ValueNotifier<String?> activeVendorIdNotifier = ValueNotifier<String?>(null);
final ValueNotifier<String> activeShopUrlNotifier = ValueNotifier<String>('');
final ValueNotifier<bool> activeShowQrOnLoadNotifier = ValueNotifier<bool>(false);

/// Global root navigator key to ensure clean modal/route dismissal.
final GlobalKey<NavigatorState> rootNavigatorKey = GlobalKey<NavigatorState>();

/// Migrates any stale or empty cached host settings in [prefs] to [ApiConfig.restBaseUrl].
Future<String> loadNormalizedShopUrl(SharedPreferences prefs) async {
  final savedHostIp = prefs.getString('host_ip')?.trim() ?? '';
  if (savedHostIp.isNotEmpty && !ApiConfig.hasOutdatedLocalHost(savedHostIp)) {
    ApiConfig.hostIp = savedHostIp;
  }

  const hostKeys = [
    'host_url',
    'api_host',
    'backend_host',
    'base_host',
    'host_ip',
    'server_host',
  ];
  for (final key in hostKeys) {
    final cachedHost = prefs.getString(key);
    if (cachedHost != null &&
        (cachedHost.trim().isEmpty || ApiConfig.hasOutdatedLocalHost(cachedHost))) {
      await prefs.setString(key, ApiConfig.restBaseUrl);
    }
  }

  final currentHostUrl = prefs.getString('host_url') ?? '';
  if (currentHostUrl.trim().isEmpty || ApiConfig.hasOutdatedLocalHost(currentHostUrl)) {
    await prefs.setString('host_url', ApiConfig.restBaseUrl);
  }

  final vendorId = prefs.getString('vendor_id')?.trim() ?? '';
  final rawShopUrl = prefs.getString('shop_url')?.trim() ?? '';
  if (rawShopUrl.isEmpty) {
    if (vendorId.isNotEmpty) {
      final fallbackShopUrl = ApiConfig.customerShopUrl(vendorId);
      await prefs.setString('shop_url', fallbackShopUrl);
      return fallbackShopUrl;
    }
    return '';
  }

  final normalizedShopUrl = ApiConfig.normalizeLegacyHost(rawShopUrl);
  if (normalizedShopUrl != rawShopUrl) {
    await prefs.setString('shop_url', normalizedShopUrl);
  }
  return normalizedShopUrl;
}

@pragma('vm:entry-point')
Future<void> _firebaseMessagingBackgroundHandler(RemoteMessage message) async {
  try {
    await Firebase.initializeApp();

    if (message.notification != null) {
      return;
    }

    final title = message.data['title'] ?? 'New Print Job';
    final body = message.data['body'] ?? 'New order received';
    final payload = message.data['order_id'] ?? message.data['payload'];
    await NotificationService.showJobNotification(
      title: title,
      body: body,
      payload: payload,
      isBackground: true,
    );
  } catch (e) {
    debugPrint('FCM background handler error: $e');
  }
}

void main() async {
  WidgetsFlutterBinding.ensureInitialized();

  FlutterError.onError = (FlutterErrorDetails details) {
    FlutterError.presentError(details);
    debugPrint('FlutterError: ${details.exceptionAsString()}');
  };
  PlatformDispatcher.instance.onError = (Object error, StackTrace stack) {
    debugPrint('Unhandled async error: $error');
    return true;
  };

  try {
    await Firebase.initializeApp();
    FirebaseMessaging.onBackgroundMessage(_firebaseMessagingBackgroundHandler);
  } catch (e) {
    debugPrint('Firebase init note on startup: $e');
  }

  await SystemChrome.setEnabledSystemUIMode(
    SystemUiMode.manual,
    overlays: [SystemUiOverlay.top],
  );

  SystemChrome.setSystemUIChangeCallback((systemOverlaysAreVisible) async {
    if (systemOverlaysAreVisible) {
      await Future.delayed(const Duration(seconds: 2));
      await SystemChrome.setEnabledSystemUIMode(
        SystemUiMode.manual,
        overlays: [SystemUiOverlay.top],
      );
    }
  });

  final prefs = await SharedPreferences.getInstance();
  final savedVendorId = prefs.getString('vendor_id');
  final savedShopUrl = await loadNormalizedShopUrl(prefs);

  activeVendorIdNotifier.value = savedVendorId;
  activeShopUrlNotifier.value = savedShopUrl;
  activeShowQrOnLoadNotifier.value = false;

  NotificationService.initialize();

  runApp(const PrintPulseVendorApp());
}

class PrintPulseVendorApp extends StatelessWidget {
  const PrintPulseVendorApp({super.key});

  @override
  Widget build(BuildContext context) {
    return ListenableBuilder(
      listenable: Listenable.merge([
        globalThemeController,
        activeVendorIdNotifier,
        activeShopUrlNotifier,
        activeShowQrOnLoadNotifier,
      ]),
      builder: (context, _) {
        final currentVendorId = activeVendorIdNotifier.value;
        final currentShopUrl = activeShopUrlNotifier.value;
        final showQrOnLoad = activeShowQrOnLoadNotifier.value;
        final bool isAuthenticated =
            currentVendorId != null && currentVendorId.isNotEmpty;

        return MaterialApp(
          navigatorKey: rootNavigatorKey,
          title: 'PrintPulse Kiosk',
          debugShowCheckedModeBanner: false,
          theme: AppTheme.lightTheme,
          darkTheme: AppTheme.darkTheme,
          themeMode: globalThemeController.themeMode,
          themeAnimationDuration: AppTheme.themeTransitionDuration,
          themeAnimationCurve: AppTheme.themeTransitionCurve,
          home: isAuthenticated
              ? DashboardScreen(
                  key: ValueKey('dashboard_$currentVendorId'),
                  vendorId: currentVendorId,
                  shopUrl: currentShopUrl,
                  showQrOnLoad: showQrOnLoad,
                )
              : const AuthScreen(key: ValueKey('auth_screen')),
        );
      },
    );
  }
}
