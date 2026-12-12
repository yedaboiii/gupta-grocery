import 'dart:async';
import 'dart:convert';
import 'package:flutter_local_notifications/flutter_local_notifications.dart';
import 'package:http/http.dart' as http;
import 'package:permission_handler/permission_handler.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:workmanager/workmanager.dart';

const String kBaseUrl = 'https://swaraj-grocery.onrender.com';
const String kBgTaskName = 'nabiraOfferPollTask';
const String kLastNotifIdKey = 'nabira_last_seen_notif_id';

@pragma('vm:entry-point')
void callbackDispatcher() {
  Workmanager().executeTask((task, inputData) async {
    await NabiraNotificationService.initNotifications(requestPermission: false);
    await NabiraNotificationService.checkAndShowNewNotifications();
    return Future.value(true);
  });
}

class NabiraNotificationService {
  static final FlutterLocalNotificationsPlugin _plugin =
      FlutterLocalNotificationsPlugin();
  static Timer? _foregroundTimer;

  static Future<void> initNotifications({bool requestPermission = true}) async {
    const androidInit = AndroidInitializationSettings('@mipmap/ic_launcher');
    const initSettings = InitializationSettings(android: androidInit);
    await _plugin.initialize(initSettings);

    final androidPlugin = _plugin.resolvePlatformSpecificImplementation<
        AndroidFlutterLocalNotificationsPlugin>();
    await androidPlugin?.createNotificationChannel(
      const AndroidNotificationChannel(
        'nabira_offers_channel',
        'Offers & Order Updates',
        description: "Nabira's Shree Super Market deals, restocks, and order alerts",
        importance: Importance.max,
        playSound: true,
        enableVibration: true,
      ),
    );

    if (requestPermission) {
      final status = await Permission.notification.status;
      if (!status.isGranted) {
        await Permission.notification.request();
      }
      await androidPlugin?.requestNotificationsPermission();
    }
  }

  static Future<void> startPolling() async {
    await initNotifications(requestPermission: true);
    await checkAndShowNewNotifications();

    _foregroundTimer?.cancel();
    _foregroundTimer = Timer.periodic(
      const Duration(seconds: 45),
      (_) => checkAndShowNewNotifications(),
    );

    await Workmanager().initialize(callbackDispatcher, isInDebugMode: false);
    await Workmanager().registerPeriodicTask(
      'nabira_periodic_offer_check',
      kBgTaskName,
      frequency: const Duration(minutes: 15),
      constraints: Constraints(networkType: NetworkType.connected),
      existingWorkPolicy: ExistingPeriodicWorkPolicy.keep,
    );
  }

  static Future<void> checkAndShowNewNotifications() async {
    try {
      final prefs = await SharedPreferences.getInstance();
      final lastSeenId = prefs.getInt(kLastNotifIdKey) ?? 0;
      final resp = await http
          .get(Uri.parse('$kBaseUrl/api/notifications/latest?since_id=$lastSeenId'))
          .timeout(const Duration(seconds: 10));
      if (resp.statusCode != 200) return;

      final body = jsonDecode(resp.body) as Map<String, dynamic>;
      final items = (body['notifications'] as List<dynamic>? ?? []);
      int maxId = lastSeenId;

      for (final raw in items) {
        final item = raw as Map<String, dynamic>;
        final id = (item['id'] as num?)?.toInt() ?? 0;
        if (id <= lastSeenId) continue;
        if (id > maxId) maxId = id;

        final title = (item['title'] ?? "Nabira's Shree Super Market").toString();
        final message = (item['body'] ?? 'New offer available in Katol!').toString();

        await _plugin.show(
          id,
          title,
          message,
          NotificationDetails(
            android: AndroidNotificationDetails(
              'nabira_offers_channel',
              'Offers & Order Updates',
              channelDescription: "Nabira's Shree Super Market deals & order alerts",
              importance: Importance.max,
              priority: Priority.high,
              styleInformation: BigTextStyleInformation(message),
            ),
          ),
        );
      }

      if (maxId > lastSeenId) {
        await prefs.setInt(kLastNotifIdKey, maxId);
      }
    } catch (_) {}
  }
}
