# Biz-E for Android

A thin app around the Biz-E website. The pages are the same ones the browser gets, so a web release
reaches the app without a new APK. What lives here is what a web page can't do inside an app: camera
permission, taking photos, downloads, printing, the back button, opening outside links in Chrome and
the offline screen (`app/src/main/java/nz/bize/app/MainActivity.java`).

`android/` is left out of the server's container images (`.dockerignore`).

## Build

Needs JDK 17 and the Android SDK (platform 36). Put the SDK path in `android/local.properties`
(`sdk.dir=/path/to/sdk`, not committed), then:

```bash
cd android
./gradlew assembleStagingDebug assembleLabDebug   # APKs land in app/build/outputs/apk/
```

| Flavour | Opens | For |
|---|---|---|
| `staging` | https://test.biz-e.app | a real phone |
| `lab` | https://localhost:18765 | an emulator, with `adb reverse tcp:18765 tcp:<server>` |

The `lab` flavour also needs the local server's certificate in `app/src/lab/res/raw/` (not committed).

## Signing in

Google refuses to sign people in inside an embedded browser, so Google and Xero open in the phone's
browser. When they are done, Biz-E's page there opens the app again with the answer, and the app
finishes with its own session (`app/features/phone_app/hand_back.py` on the server).

`test.biz-e.app` sits behind Cloudflare Access. The app can pass it with an emailed code once !889 is
live.

## Not here yet

Release signing. Debug builds are signed with a throwaway key, so installing a release build later
means uninstalling the debug one first.
