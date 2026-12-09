import 'package:flutter_test/flutter_test.dart';
import 'package:flutterapk/main.dart';

void main() {
  testWidgets('Swaraj Grocery app boots', (WidgetTester tester) async {
    await tester.pumpWidget(const SwarajGroceryApp());
    expect(find.text('Swaraj Grocery'), findsOneWidget);
  });
}