import 'dart:async';
import 'notification_service.dart';
import 'nabiras_theme.dart';
import 'dart:io';
import 'package:flutter/material.dart';
import 'package:image_picker/image_picker.dart';
import 'package:permission_handler/permission_handler.dart';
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

Future<void> main() async {
  WidgetsFlutterBinding.ensureInitialized();
  await Permission.locationWhenInUse.request();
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
    _initWebView();
  }

  Future<void> _initWebView() async {
    final controller = WebViewController()
      ..setJavaScriptMode(JavaScriptMode.unrestricted)
      ..setNavigationDelegate(
        NavigationDelegate(
          onPageStarted: (_) {
            if (mounted) setState(() => _isLoading = true);
          },
          onPageFinished: (_) {
            if (mounted) setState(() => _isLoading = false);
          },
        ),
      );

    controller.loadRequest(Uri.parse('https://swaraj-grocery.onrender.com'));
    enableAndroidCameraFilePicker(controller);
    enableAndroidGeolocation(controller);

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
