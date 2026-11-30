import { Linking, Platform } from 'react-native';
import * as Speech from 'expo-speech';
import * as Haptics from 'expo-haptics';
import * as Location from 'expo-location';

export function speakZh(text: string, interrupt = true): void {
  const clean = String(text || '').trim();
  if (!clean) return;
  try {
    if (interrupt) {
      Speech.stop();
    }
    Speech.speak(clean, {
      language: 'zh-CN',
      rate: Platform.OS === 'ios' ? 0.52 : 1.0,
      pitch: 1.0,
    });
  } catch {
    // Web / simulator without TTS voices fails gracefully
  }
}

export function stopSpeaking(): void {
  try {
    Speech.stop();
  } catch {
    // ignore
  }
}

export async function hapticLight(): Promise<void> {
  if (Platform.OS === 'web') return;
  try {
    await Haptics.impactAsync(Haptics.ImpactFeedbackStyle.Light);
  } catch {
    // ignore
  }
}

export async function hapticSuccess(): Promise<void> {
  if (Platform.OS === 'web') return;
  try {
    await Haptics.notificationAsync(Haptics.NotificationFeedbackType.Success);
  } catch {
    // ignore
  }
}

export async function hapticWarning(): Promise<void> {
  if (Platform.OS === 'web') return;
  try {
    await Haptics.notificationAsync(Haptics.NotificationFeedbackType.Warning);
  } catch {
    // ignore
  }
}

export async function getDeviceLocation(): Promise<{ lon: number; lat: number } | null> {
  if (Platform.OS === 'web') return null;
  try {
    const { status } = await Location.requestForegroundPermissionsAsync();
    if (status !== 'granted') return null;
    const pos = await Location.getCurrentPositionAsync({
      accuracy: Location.Accuracy.Balanced,
    });
    return {
      lon: pos.coords.longitude,
      lat: pos.coords.latitude,
    };
  } catch {
    return null;
  }
}

export async function openExternalNavigation(
  lat: number,
  lon: number,
  label: string
): Promise<boolean> {
  const encoded = encodeURIComponent(label || '目的地');
  const candidates =
    Platform.OS === 'ios'
      ? [
          `iosamap://navi?sourceApplication=HeatShield&poiname=${encoded}&lat=${lat}&lon=${lon}&dev=1`,
          `http://maps.apple.com/?daddr=${lat},${lon}&dirflg=w`,
        ]
      : Platform.OS === 'android'
      ? [
          `androidamap://navi?sourceApplication=HeatShield&poiname=${encoded}&lat=${lat}&lon=${lon}&dev=1`,
          `geo:${lat},${lon}?q=${lat},${lon}(${encoded})`,
        ]
      : [`https://uri.amap.com/marker?position=${lon},${lat}&name=${encoded}`];

  for (const url of candidates) {
    try {
      const supported = await Linking.canOpenURL(url);
      if (supported) {
        await Linking.openURL(url);
        return true;
      }
    } catch {
      // try next URL
    }
  }
  return false;
}
