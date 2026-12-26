import 'dart:async';
import 'dart:io';
import 'package:audioplayers/audioplayers.dart';
import 'package:firebase_core/firebase_core.dart';
import 'package:firebase_messaging/firebase_messaging.dart';
import 'package:flutter/foundation.dart';
import 'package:flutter/services.dart';
import 'package:flutter_local_notifications/flutter_local_notifications.dart';
import 'sound_service.dart';

/// NotificationService coordinates high-priority Android notification banners
/// and foreground audio chimes for incoming print jobs and payment claims.
class NotificationService {
  static final FlutterLocalNotificationsPlugin _notificationsPlugin =
      FlutterLocalNotificationsPlugin();

  static AudioPlayer? _foregroundPlayer;
  static StreamSubscription<RemoteMessage>? _fcmSubscription;
  static Completer<void>? _initCompleter;
  static int _initGeneration = 0;
  static bool _initialized = false;
  static bool _channelInitialized = false;
  static int _notificationCounter = 1000;
  static final Map<String, int> _recentAlertTimestamps = <String, int>{};

  static int _generateNotificationId(String? payload, int? explicitId) {
    if (explicitId != null) return explicitId;
    if (payload != null && payload.trim().isNotEmpty) {
      // Deterministic FNV-1a 32-bit hash (stable across isolates & restarts)
      int hash = 0x811c9dc5;
      for (final codeUnit in payload.trim().codeUnits) {
        hash ^= codeUnit;
        hash = (hash * 0x01000193) & 0x7fffffff;
      }
      return hash;
    }
    return ++_notificationCounter;
  }

  static String _normalizeEventType(String eventType) {
    final normalized = eventType.trim().toLowerCase();
    if (normalized == 'new_order' ||
        normalized == 'order_paid' ||
        normalized == 'paid') {
      return 'order_paid';
    }
    if (normalized == 'pending_cash' ||
        normalized == 'cash_at_counter' ||
        normalized == 'cash_selected') {
      return 'cash_selected';
    }
    if (normalized == 'upi_claimed' ||
        normalized == 'paid_queued' ||
        normalized == 'payment_claimed' ||
        normalized == 'payment-claimed') {
      return 'payment-claimed';
    }
    return normalized.isNotEmpty ? normalized : 'default';
  }

  static bool shouldDeduplicate(String? payload, {String eventType = 'default'}) {
    if (payload == null || payload.trim().isEmpty) return false;
    final cleanKey = '${payload.trim()}::${_normalizeEventType(eventType)}';
    final now = DateTime.now().millisecondsSinceEpoch;
    _recentAlertTimestamps.removeWhere((_, time) => now - time > 60000);

    if (_recentAlertTimestamps.containsKey(cleanKey)) {
      final lastTime = _recentAlertTimestamps[cleanKey]!;
      if (now - lastTime < 4000) {
        return true;
      }
    }
    _recentAlertTimestamps[cleanKey] = now;
    return false;
  }

  static const String channelId = 'printpulse_urgent_jobs_v2';
  static const String channelName = 'PrintPulse Urgent Jobs & Payments';
  static const String channelDescription =
      'Immediate alerts for incoming customer print jobs and payment claims.';

  static const AndroidNotificationChannel urgentJobsChannel =
      AndroidNotificationChannel(
    channelId,
    channelName,
    description: channelDescription,
    importance: Importance.max,
    playSound: true,
    sound: RawResourceAndroidNotificationSound('new_job'),
    enableVibration: true,
  );

  /// Lightweight channel setup safe for headless background FCM isolates.
  static Future<void> initializeForBackground() async {
    if (_channelInitialized) return;
    try {
      const AndroidInitializationSettings androidSettings =
          AndroidInitializationSettings('ic_notification');
      const DarwinInitializationSettings iosSettings =
          DarwinInitializationSettings(
        requestAlertPermission: false,
        requestBadgePermission: false,
        requestSoundPermission: false,
      );
      await _notificationsPlugin.initialize(
        settings: const InitializationSettings(
          android: androidSettings,
          iOS: iosSettings,
        ),
      );
      if (!kIsWeb && Platform.isAndroid) {
        final androidImplementation = _notificationsPlugin
            .resolvePlatformSpecificImplementation<
                AndroidFlutterLocalNotificationsPlugin>();
        if (androidImplementation != null) {
          await androidImplementation
              .createNotificationChannel(urgentJobsChannel);
        }
      }
      _channelInitialized = true;
    } catch (e) {
      debugPrint('NotificationService background init error: $e');
    }
  }

  /// Initializes the local notifications plugin, registers the Android 13+ channel,
  /// requests POST_NOTIFICATIONS runtime permissions, and attaches FCM listeners once.
  static Future<void> initialize() async {
    if (_initialized) return;
    if (_initCompleter != null) {
      return _initCompleter!.future;
    }

    final int initGen = ++_initGeneration;
    final completer = Completer<void>();
    _initCompleter = completer;

    try {
      const AndroidInitializationSettings androidSettings =
          AndroidInitializationSettings('ic_notification');

      const DarwinInitializationSettings iosSettings =
          DarwinInitializationSettings(
        requestAlertPermission: true,
        requestBadgePermission: true,
        requestSoundPermission: true,
      );

      const InitializationSettings initSettings = InitializationSettings(
        android: androidSettings,
        iOS: iosSettings,
      );

      await _notificationsPlugin.initialize(
        settings: initSettings,
        onDidReceiveNotificationResponse: (NotificationResponse response) {
          if (kDebugMode) {
            debugPrint(
                'Notification clicked with payload: ${response.payload}');
          }
        },
      );

      if (!kIsWeb && Platform.isAndroid) {
        try {
          final androidImplementation = _notificationsPlugin
              .resolvePlatformSpecificImplementation<
                  AndroidFlutterLocalNotificationsPlugin>();

          if (androidImplementation != null) {
            await androidImplementation
                .createNotificationChannel(urgentJobsChannel);

            final granted =
                await androidImplementation.requestNotificationsPermission();
            debugPrint('Android Notification Permission Granted: $granted');
          }
        } catch (platformErr) {
          debugPrint('Android notification platform setup note: $platformErr');
        }
      }

      if (initGen != _initGeneration) {
        completer.complete();
        return;
      }
      _channelInitialized = true;
      _initialized = true;
      debugPrint('NotificationService initialized with channel $channelId');

      try {
        await Firebase.initializeApp();
        if (initGen != _initGeneration) {
          completer.complete();
          return;
        }
        await FirebaseMessaging.instance
            .setForegroundNotificationPresentationOptions(
          alert: false,
          badge: true,
          sound: false,
        );

        if (initGen != _initGeneration) {
          completer.complete();
          return;
        }
        await _fcmSubscription?.cancel();
        if (initGen != _initGeneration) {
          completer.complete();
          return;
        }
        _fcmSubscription =
            FirebaseMessaging.onMessage.listen((RemoteMessage message) {
          final title = message.notification?.title ??
              message.data['title'] ??
              'New Print Job';
          final body = message.notification?.body ??
              message.data['body'] ??
              'New order received';
          final payload = message.data['order_id'] ?? message.data['payload'];
          final eventType =
              message.data['event'] ?? message.data['status'] ?? 'fcm';
          alertNewJob(
            title: title,
            body: body,
            payload: payload,
            eventType: eventType,
          );
        });
      } catch (fcmErr) {
        debugPrint('FCM initialization note: $fcmErr');
      }
      completer.complete();
    } catch (e) {
      debugPrint('NotificationService initialize error: $e');
      _initCompleter = null;
      completer.complete();
    }
  }

  /// Subscribes to normalized vendor-specific FCM topic so background pushes wake up the device.
  static Future<void> subscribeToVendorTopic(String vendorId) async {
    try {
      final clean = vendorId
          .trim()
          .toLowerCase()
          .replaceAll(RegExp(r'[^a-z0-9_-]'), '_');
      if (clean.isNotEmpty) {
        await FirebaseMessaging.instance.subscribeToTopic('vendor-$clean');
        if (kDebugMode) {
          debugPrint('Subscribed to FCM topic: vendor-$clean');
        }
      }
    } catch (e) {
      debugPrint('FCM subscribe topic note: $e');
    }
  }

  /// Unsubscribes from the vendor FCM topics on sign-out to prevent cross-account leakage.
  static Future<void> unsubscribeFromVendorTopic(String vendorId) async {
    try {
      final clean = vendorId
          .trim()
          .toLowerCase()
          .replaceAll(RegExp(r'[^a-z0-9_-]'), '_');
      if (clean.isNotEmpty) {
        await FirebaseMessaging.instance.unsubscribeFromTopic('vendor-$clean');
      }
      await FirebaseMessaging.instance.unsubscribeFromTopic('all_vendors');
    } catch (e) {
      debugPrint('FCM unsubscribe topic note: $e');
    }
  }

  /// Explicitly requests notification permissions from the host platform (Android 13+ / iOS).
  /// Calls [initialize] first if not already initialized.
  static Future<bool?> requestPermission() async {
    if (!_initialized) {
      await initialize();
    }

    if (!kIsWeb && Platform.isAndroid) {
      try {
        final androidImplementation = _notificationsPlugin
            .resolvePlatformSpecificImplementation<
                AndroidFlutterLocalNotificationsPlugin>();
        if (androidImplementation != null) {
          final granted =
              await androidImplementation.requestNotificationsPermission();
          debugPrint('Android Notification Permission Granted: $granted');
          return granted;
        }
      } catch (platformErr) {
        debugPrint('Error requesting Android notification permission: $platformErr');
      }
    } else if (!kIsWeb && Platform.isIOS) {
      try {
        final iosImplementation = _notificationsPlugin
            .resolvePlatformSpecificImplementation<
                IOSFlutterLocalNotificationsPlugin>();
        if (iosImplementation != null) {
          final granted = await iosImplementation.requestPermissions(
            alert: true,
            badge: true,
            sound: true,
          );
          debugPrint('iOS Notification Permission Granted: $granted');
          return granted;
        }
      } catch (platformErr) {
        debugPrint('Error requesting iOS notification permission: $platformErr');
      }
    }
    return null;
  }

  /// Displays a heads-up system notification banner and triggers vibration / native sound.
  static Future<void> showJobNotification({
    required String title,
    required String body,
    String? payload,
    int? notificationId,
    bool isBackground = false,
  }) async {
    try {
      if (isBackground) {
        await initializeForBackground();
      } else if (!_initialized) {
        await initialize();
      }

      final id = _generateNotificationId(payload, notificationId);
      final tag = (payload != null && payload.trim().isNotEmpty)
          ? 'order_${payload.trim()}'
          : null;

      final AndroidNotificationDetails androidDetails =
          AndroidNotificationDetails(
        channelId,
        channelName,
        channelDescription: channelDescription,
        importance: Importance.max,
        priority: Priority.max,
        playSound: true,
        sound: const RawResourceAndroidNotificationSound('new_job'),
        enableVibration: true,
        icon: 'ic_notification',
        largeIcon: const DrawableResourceAndroidBitmap('app_icon'),
        category: AndroidNotificationCategory.event,
        visibility: NotificationVisibility.private,
        channelShowBadge: true,
        tag: tag,
      );

      const DarwinNotificationDetails iosDetails = DarwinNotificationDetails(
        presentAlert: true,
        presentBadge: true,
        presentSound: true,
        sound: 'new_job.mp3',
      );

      final NotificationDetails platformDetails = NotificationDetails(
        android: androidDetails,
        iOS: iosDetails,
      );

      await _notificationsPlugin.show(
        id: id,
        title: title,
        body: body,
        notificationDetails: platformDetails,
        payload: payload,
      );
    } catch (e) {
      debugPrint('Error showing local notification: $e');
    }
  }

  /// Triggers an explicit foreground audio chime so sound plays reliably
  /// even while the vendor app is open in the foreground.
  static Future<void> playForegroundChime() async {
    try {
      try {
        HapticFeedback.heavyImpact().catchError((_) {});
        SystemSound.play(SystemSoundType.alert).catchError((_) {});
      } catch (_) {}

      _foregroundPlayer ??= AudioPlayer();

      try {
        await _foregroundPlayer!.setAudioContext(
          AudioContext(
            android: const AudioContextAndroid(
              isSpeakerphoneOn: true,
              stayAwake: true,
              contentType: AndroidContentType.sonification,
              usageType: AndroidUsageType.notification,
              audioFocus: AndroidAudioFocus.gainTransientMayDuck,
            ),
            iOS: AudioContextIOS(
              category: AVAudioSessionCategory.ambient,
              options: const {
                AVAudioSessionOptions.mixWithOthers,
                AVAudioSessionOptions.duckOthers,
              },
            ),
          ),
        );
      } catch (_) {}

      if (_foregroundPlayer!.state == PlayerState.playing) {
        await _foregroundPlayer!.seek(Duration.zero);
      } else {
        await _foregroundPlayer!.stop();
      }

      try {
        await _foregroundPlayer!.play(AssetSource('sounds/new_job.mp3'));
      } catch (assetErr) {
        debugPrint('NotificationService asset audio fallback: $assetErr');
        await SoundService.playOrderChime();
      }
    } catch (e) {
      debugPrint('NotificationService playForegroundChime error: $e');
      try {
        await SoundService.playOrderChime();
      } catch (_) {}
    }
  }

  /// Combined helper: fires heads-up banner and immediate foreground chime.
  /// Automatically deduplicates event bursts for the same (orderId, eventType).
  static Future<void> alertNewJob({
    required String title,
    required String body,
    String? payload,
    int? notificationId,
    String eventType = 'default',
  }) async {
    if (shouldDeduplicate(payload, eventType: eventType)) {
      return;
    }

    await Future.wait([
      showJobNotification(
        title: title,
        body: body,
        payload: payload,
        notificationId: notificationId,
      ),
      playForegroundChime(),
    ]);
  }

  static void dispose() {
    try {
      _initGeneration++;
      _initialized = false;
      _initCompleter = null;
      _fcmSubscription?.cancel();
      _fcmSubscription = null;
      _foregroundPlayer?.dispose();
      _foregroundPlayer = null;
    } catch (_) {}
  }
}
