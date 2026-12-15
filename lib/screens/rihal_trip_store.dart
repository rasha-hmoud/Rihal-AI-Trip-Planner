import 'package:flutter/foundation.dart';
import 'package:latlong2/latlong.dart';

/// حفظ مؤقت داخل جلسة التطبيق، دون قاعدة بيانات.
class RihalTripStore {
  static final ValueNotifier<bool> isSaved = ValueNotifier<bool>(false);
  static void save() => isSaved.value = true;

  // ==========================================================================
  // بيانات الرحلة التي تُرسل إلى مخطط الذكاء الاصطناعي
  // تُعبّأ من Trip Setup ثم من Explore.
  // ==========================================================================

  static DateTime? startDate;
  static DateTime? endDate;

  /// morning | evening | any
  static String preferredTime = 'any';

  static LatLng? homeLocation;

  /// الاهتمامات بالعربي كما يفهمها الـ Backend، مثل: أماكن دينية، مواقع تاريخية.
  static List<String> interests = <String>[];

  /// أرقام الأماكن في قاعدة البيانات (P01, P02, ...).
  static List<String> selectedPlaceIds = <String>[];
}
