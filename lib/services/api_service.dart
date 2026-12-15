import 'dart:convert';
import 'package:http/http.dart' as http;

class ApiService {
  /// يمكن تغييره عند التشغيل:
  /// flutter run --dart-define=API_BASE_URL=https://your-backend.example.com
  static const String baseUrl = String.fromEnvironment(
    'API_BASE_URL',
    defaultValue: 'http://10.0.2.2:8000',
  );

  static Future<List<dynamic>> getPlaces() async {
    final response = await http.get(Uri.parse('$baseUrl/places'));

    if (response.statusCode == 200) {
      final data = jsonDecode(utf8.decode(response.bodyBytes));
      if (data is Map<String, dynamic>) {
        return (data['places'] as List<dynamic>?) ?? <dynamic>[];
      }
      return data as List<dynamic>;
    } else {
      throw Exception('Failed to load places');
    }
  }

  /// يطلب من مخطط الذكاء الاصطناعي بناء الرحلة من أماكن قاعدة البيانات.
  static Future<Map<String, dynamic>> createTripPlan({
    required DateTime start,
    required DateTime end,
    required double lat,
    required double lng,
    required List<String> interests,
    required List<String> selectedPlaceIds,
    String preferredTime = 'any',
    String transportMode = 'auto',
    String language = 'ar',
  }) async {
    final response = await http
        .post(
          Uri.parse('$baseUrl/planner'),
          headers: {'Content-Type': 'application/json'},
          body: jsonEncode({
            'interests': interests,
            'selected_place_ids': selectedPlaceIds,
            'start_datetime': start.toIso8601String(),
            'end_datetime': end.toIso8601String(),
            'user_location': {'lat': lat, 'lng': lng},
            'preferred_time': preferredTime,
            'transport_mode': transportMode,
            'planner_mode': 'ai',
            'language': language,
          }),
        )
        .timeout(const Duration(seconds: 90));

    if (response.statusCode != 200) {
      throw Exception('Planner failed (${response.statusCode})');
    }

    return jsonDecode(utf8.decode(response.bodyBytes)) as Map<String, dynamic>;
  }
}
