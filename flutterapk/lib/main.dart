import 'dart:async';
import 'package:app_links/app_links.dart';
import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'package:flutter/material.dart';
import 'package:firebase_core/firebase_core.dart';
import 'package:firebase_messaging/firebase_messaging.dart';
import 'package:http/http.dart' as http;
import 'package:google_sign_in/google_sign_in.dart';
import 'package:image_picker/image_picker.dart';
import 'package:permission_handler/permission_handler.dart';
import 'package:sign_in_with_apple/sign_in_with_apple.dart';
import 'package:url_launcher/url_launcher.dart';
import 'package:webview_flutter/webview_flutter.dart';
import 'package:webview_flutter_android/webview_flutter_android.dart';
import 'nabiras_theme.dart';
import 'notification_service.dart';

const String kDefaultGoogleServerClientId =
    '749787197361-18i0le48vc7nmdma0u1v3qudvog2tbj8.apps.googleusercontent.com';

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


@pragma('vm:entry-point')
Future<void> _nabiraFirebaseBgHandler(RemoteMessage message) async {
  await Firebase.initializeApp();
}

Future<void> _nabiraRegisterFcmToken(String token) async {
  if (token.isEmpty) return;
  try {
    await http.post(
      Uri.parse('https://swaraj-grocery.onrender.com/api/notifications/register_token'),
      headers: {'Content-Type': 'application/json'},
      body: jsonEncode({'token': token, 'platform': 'android'}),
    );
  } catch (_) {}
}

Future<void> main() async {
  WidgetsFlutterBinding.ensureInitialized();
  await Firebase.initializeApp();
  FirebaseMessaging.onBackgroundMessage(_nabiraFirebaseBgHandler);
  final _fcm = FirebaseMessaging.instance;
  await _fcm.requestPermission(alert: true, badge: true, sound: true);
  await Permission.locationWhenInUse.request();
  await _nabiraRegisterFcmToken(await _fcm.getToken() ?? '');
  _fcm.onTokenRefresh.listen(_nabiraRegisterFcmToken);
  unawaited(NabiraNotificationService.startPolling());
  runApp(const SwarajGroceryApp());
}

class SwarajGroceryApp extends StatelessWidget {
  const SwarajGroceryApp({super.key});

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: "Nabira's Shree Super Market",
      debugShowCheckedModeBanner: false,
      theme: NabirasTheme.lightTheme,
      home: const StorefrontWebView(),
    );
  }
}

class StorefrontWebView extends StatefulWidget {
  const StorefrontWebView({super.key});

  @override
  State<StorefrontWebView> createState() => _StorefrontWebViewState();
}

class _StorefrontWebViewState extends State<StorefrontWebView> {
  WebViewController _controller = WebViewController();
  bool _isLoading = true;

  @override
  void initState() {
    super.initState();
    _initDeepLinkListener();
    _initWebView();
  }

  Future<void> _launchExternalSupport(String rawUrl) async {
    final normalized = rawUrl.startsWith('whatsapp://')
        ? 'https://wa.me/917350983323?text=Hello%20Nabira%27s%20Shree%20Super%20Market%2C%20I%20need%20help%20with%20my%20order.'
        : rawUrl;
    final uri = Uri.tryParse(normalized);
    if (uri == null) return;
    try {
      await launchUrl(uri, mode: LaunchMode.externalApplication);
    } catch (_) {}
  }

  Future<void> _pushSocialAuthToWebView(String provider, Map<String, dynamic> payload) async {
    final encoded = jsonEncode(payload);
    final js = "if (typeof window.onNativeSocialAuth === 'function') { window.onNativeSocialAuth('$provider', $encoded); }";
    try {
      await _controller.runJavaScript(js);
    } catch (_) {}
  }

  bool _googleSignInInitialized = false;

Future<void> _ensureGoogleSignInInitialized(String serverClientId) async {
  if (_googleSignInInitialized) return;
  await GoogleSignIn.instance.initialize(
    serverClientId: serverClientId,
  );
  _googleSignInInitialized = true;
}

StreamSubscription<Uri>? _authLinkSub;

  void _initDeepLinkListener() {
    if (_authLinkSub != null) return;
    final appLinks = AppLinks();
    Future<void> handleAuthUri(Uri? uri) async {
      if (uri == null || uri.scheme != 'nabiragrocery' || uri.host != 'auth') return;
      final err = (uri.queryParameters['error'] ?? '').trim();
      if (err.isNotEmpty) {
        final safe = jsonEncode(err);
        await _controller.runJavaScript(
          "if (typeof window.showAlert === 'function') { window.showAlert(\$safe, 'err'); }",
        );
        return;
      }
      final idToken = (uri.queryParameters['id_token'] ?? '').trim();
      if (idToken.isEmpty) return;
      await _pushSocialAuthToWebView('google', {
        'id_token': idToken,
        'email': uri.queryParameters['email'] ?? '',
        'name': uri.queryParameters['name'] ?? '',
      });
    }
    unawaited(appLinks.getInitialLink().then(handleAuthUri));
    _authLinkSub = appLinks.uriLinkStream.listen((uri) async {
      await handleAuthUri(uri);
      return;
      if (uri.scheme != 'nabiragrocery' || uri.host != 'auth') return;
      final err = (uri.queryParameters['error'] ?? '').trim();
      if (err.isNotEmpty) {
        final safe = jsonEncode(err);
        await _controller.runJavaScript(
          "if (typeof window.showAlert === 'function') { window.showAlert($safe, 'err'); }"
        );
        return;
      }
      final idToken = (uri.queryParameters['id_token'] ?? '').trim();
      if (idToken.isEmpty) return;
      await _pushSocialAuthToWebView('google', {
        'id_token': idToken,
        'email': uri.queryParameters['email'] ?? '',
        'name': uri.queryParameters['name'] ?? '',
      });
    });
  }

  Future<void> _handleNativeGoogleSignIn() async {
    try {
      final authUri = Uri.parse('https://swaraj-grocery.onrender.com/api/auth/google/start');
      final launched = await launchUrl(authUri, mode: LaunchMode.externalApplication);
      if (!launched) {
        await _controller.runJavaScript(
          "if (typeof window.showAlert === 'function') { window.showAlert('Could not open browser for Google Sign-In.', 'err'); }"
        );
      }
    } catch (e) {
      final safe = jsonEncode('Google Sign-In launch error: $e');
      await _controller.runJavaScript(
        "if (typeof window.showAlert === 'function') { window.showAlert($safe, 'err'); }"
      );
    }
  }

  Future<void> _handleNativeAppleSignIn() async {
    try {
      final credential = await SignInWithApple.getAppleIDCredential(
        scopes: [
          AppleIDAuthorizationScopes.email,
          AppleIDAuthorizationScopes.fullName,
        ],
      );
      final token = credential.identityToken ?? '';
      if (token.isEmpty) return;
      final given = credential.givenName ?? '';
      final family = credential.familyName ?? '';
      final fullName = '$given $family'.trim();
      await _pushSocialAuthToWebView('apple', {
        'id_token': token,
        'email': credential.email ?? '',
        'name': fullName,
      });
    } catch (_) {}
  }

  Future<void> _handleNativeAuthMessage(String rawMessage) async {
    try {
      final decoded = jsonDecode(rawMessage);
      if (decoded is! Map) return;
      final action = (decoded['action'] ?? '').toString().trim();
      if (action == 'google_signin') {
        await _handleNativeGoogleSignIn();
      } else if (action == 'apple_signin') {
        await _handleNativeAppleSignIn();
      }
    } catch (_) {}
  }

  Future<void> _initWebView() async {
    final controller = WebViewController()
      ..setJavaScriptMode(JavaScriptMode.unrestricted)
      ..addJavaScriptChannel(
        'NabiraNativeAuth',
        onMessageReceived: (JavaScriptMessage msg) {
          unawaited(_handleNativeAuthMessage(msg.message));
        },
      )
      ..setNavigationDelegate(
        NavigationDelegate(
          onNavigationRequest: (NavigationRequest request) {
            final u = request.url;
            if (u.startsWith('tel:') ||
                u.startsWith('whatsapp:') ||
                u.contains('wa.me/')) {
              _launchExternalSupport(u);
              return NavigationDecision.prevent;
            }
            return NavigationDecision.navigate;
          },
          onPageStarted: (_) {
            if (mounted) setState(() => _isLoading = true);
          },
          onPageFinished: (_) {
            if (mounted) setState(() => _isLoading = false);
          },
        ),
      );

    await controller.clearCache();
    await controller.loadRequest(Uri.parse('https://swaraj-grocery.onrender.com'));
    await enableAndroidCameraFilePicker(controller);
    await enableAndroidGeolocation(controller);

    if (!mounted) return;
    setState(() {
      _controller = controller;
    });
  }

  @override
  Widget build(BuildContext context) {
    return PopScope(
      canPop: false,
      onPopInvokedWithResult: (didPop, _) async {
        if (didPop) return;
        if (await _controller.canGoBack()) {
          await _controller.goBack();
        }
      },
      child: Scaffold(
        body: SafeArea(
          child: Stack(
            children: [
              WebViewWidget(controller: _controller),
              if (_isLoading)
                const Center(child: CircularProgressIndicator()),
            ],
          ),
        ),
      ),
    );
  }
}

Future<void> enableAndroidGeolocation(WebViewController controller) async {
  final platformController = controller.platform;
  if (platformController is AndroidWebViewController) {
    await platformController.setGeolocationPermissionsPromptCallbacks(
      onShowPrompt: (GeolocationPermissionsRequestParams request) async {
        return const GeolocationPermissionsResponse(
          allow: true,
          retain: true,
        );
      },
    );
  }
}