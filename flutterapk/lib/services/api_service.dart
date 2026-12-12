import 'dart:convert';
import 'dart:io';
import 'package:http/http.dart' as http;
import 'package:image_picker/image_picker.dart';
import 'package:permission_handler/permission_handler.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:webview_flutter/webview_flutter.dart';
import 'package:webview_flutter_android/webview_flutter_android.dart';

Future<void> enableAndroidCameraFilePicker(WebViewController controller) async {
  if (controller.platform is! AndroidWebViewController) return;

  final androidController = controller.platform as AndroidWebViewController;
  await androidController.setOnShowFileSelector((FileSelectorParams params) async {
    final camStatus = await Permission.camera.request();
    final picker = ImagePicker();
    XFile? picked;

    if (camStatus.isGranted) {
      picked = await picker.pickImage(
        source: ImageSource.camera,
        imageQuality: 85,
      );
    }

    picked ??= await picker.pickImage(
      source: ImageSource.gallery,
      imageQuality: 85,
    );

    if (picked == null) return <String>[];
    return <String>[Uri.file(File(picked.path).path).toString()];
  });
}

class ApiService {
  static const String defaultBaseUrl = 'https://swaraj-grocery.onrender.com';
  static const String _prefsBaseUrlKey = 'swaraj_api_base_url';

  static Future<String> getBaseUrl() async {
    final prefs = await SharedPreferences.getInstance();
    final saved = prefs.getString(_prefsBaseUrlKey);
    if (saved != null && saved.trim().isNotEmpty) {
      return saved.trim().replaceAll(RegExp(r'/+$'), '');
    }
    return defaultBaseUrl;
  }

  static Future<void> setBaseUrl(String url) async {
    final prefs = await SharedPreferences.getInstance();
    await prefs.setString(_prefsBaseUrlKey, url.trim().replaceAll(RegExp(r'/+$'), ''));
  }

  static Future> fetchStorefront() async {
    final String baseUrl = await getBaseUrl();
    final response = await http
        .get(Uri.parse(baseUrl + '/api/mobile/catalog'))
        .timeout(const Duration(seconds: 20));

    if (response.statusCode != 200) {
      throw Exception('Catalog request failed');
    }

    final decoded = jsonDecode(response.body) as Map<String, dynamic>;
    if (decoded['ok'] != true) {
      throw Exception(decoded['error']?.toString() ?? 'Failed to load catalog');
    }
    return decoded;
  }

  static Future> placeOrder({
    required String customerName,
    required String customerPhone,
    required String area,
    required String houseNo,
    required String localityTown,
    required String paymentMode,
    required List> items,
  }) async {
    final String baseUrl = await getBaseUrl();
    final response = await http
        .post(
          Uri.parse(baseUrl + '/api/mobile/checkout'),
          headers: {'Content-Type': 'application/json'},
          body: jsonEncode({
            'customer_name': customerName,
            'customer_phone': customerPhone,
            'area': area,
            'house_no': houseNo,
            'locality_town': localityTown,
            'payment_mode': paymentMode,
            'items': items,
          }),
        )
        .timeout(const Duration(seconds: 20));

    return jsonDecode(response.body) as Map<String, dynamic>;
  }

  static Future> sendOtp(String email) async {
    final String baseUrl = await getBaseUrl();
    final response = await http
        .post(
          Uri.parse(baseUrl + '/api/send_otp'),
          headers: {'Content-Type': 'application/json'},
          body: jsonEncode({'email': email}),
        )
        .timeout(const Duration(seconds: 20));
    return jsonDecode(response.body) as Map<String, dynamic>;
  }

  static Future> verifyOtp(String email, String otp) async {
    final String baseUrl = await getBaseUrl();
    final response = await http
        .post(
          Uri.parse(baseUrl + '/api/verify_otp'),
          headers: {'Content-Type': 'application/json'},
          body: jsonEncode({'email': email, 'otp': otp}),
        )
        .timeout(const Duration(seconds: 20));
    return jsonDecode(response.body) as Map<String, dynamic>;
  }
}