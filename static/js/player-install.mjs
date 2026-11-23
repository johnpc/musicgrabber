// How to install the Native player in the browser at hand, for its Install
// dialog. Chromium browsers can offer a prompt the page can trigger. Other
// browsers put their install options in their own menus or toolbars.
//
// Steps mark bold text with **double asterisks**; the page turns those into
// <strong>. Pass something shaped like `navigator`.

export function installSteps({ userAgent = '', platform = '', maxTouchPoints = 0 } = {}) {
    // An iPad asks for the desktop site and calls itself a Mac, touch screen and all.
    const appleTouch = /iPad|iPhone|iPod/.test(userAgent) || (platform === 'MacIntel' && maxTouchPoints > 1);
    const android = /Android/.test(userAgent);
    const firefox = /Firefox\/|FxiOS\//.test(userAgent);
    const chromium = !firefox && /Chrome\/|Chromium\/|Edg\//.test(userAgent);
    const macSafari = /Macintosh/.test(userAgent) && /Safari\//.test(userAgent);

    if (appleTouch) {
        return {
            title: 'Put the player on your home screen',
            steps: [
                'In Safari, tap **Share** in the toolbar or the page menu.',
                'Choose **Add to Home Screen**. Turn on **Open as Web App** if offered, then tap **Add**.',
            ],
            note: 'Open the player from its new icon. It has storage of its own, so sign in there once, and saved music stays put.',
        };
    }
    if (android) {
        return {
            title: 'Put the player on your home screen',
            steps: [
                `Open ${firefox ? "Firefox's" : "the browser's"} menu, the **⋮** button.`,
                firefox
                    ? 'Choose **Install**, or **Add app to Home screen** in some versions.'
                    : 'Choose **Install app**, or **Add to Home screen**.',
            ],
            note: 'Open the player from its new icon. It opens full screen and plays saved music with no signal.',
        };
    }
    if (firefox) {
        const version = Number(userAgent.match(/Firefox\/(\d+)/)?.[1]);
        if (/Windows/.test(userAgent) && version >= 143) {
            return {
                title: 'Install the player in Firefox',
                steps: [
                    'Click the **web apps** button in the address bar to install the player.',
                    'Open the player from the **Start menu** or pin it to the taskbar.',
                ],
                note: 'If the button is missing, update Firefox and use a regular browsing window. Microsoft Store builds need Firefox 150 or later.',
            };
        }
        return {
            title: 'Firefox cannot install the player',
            steps: [
                /Windows/.test(userAgent)
                    ? 'Update Firefox to use its web apps button, or open the player in **Chrome** or **Edge** and use the install button in the address bar.'
                    : 'Open the player in **Chrome** or **Edge** to use the install button in the address bar. On a Mac, Safari also offers **Add to Dock**.',
                'In Firefox the player carries on working in a tab, saved music and all. Pinning the tab keeps it handy.',
            ],
            note: '',
        };
    }
    if (chromium) {
        return {
            title: 'Install the player',
            steps: [
                'Look for the **install** icon at the right-hand end of the address bar.',
                "No icon? Open the browser's menu and choose **Install**. Edge keeps it under **Apps**.",
            ],
            note: 'Already installed? Open it from your apps instead.',
        };
    }
    if (macSafari) {
        return {
            title: 'Put the player in your Dock',
            steps: [
                'In Safari, choose **File**, then **Add to Dock**. This needs macOS Sonoma or later.',
            ],
            note: 'Open the player from the Dock. Sign in there once; it keeps its own storage.',
        };
    }
    return {
        title: 'Installing the player',
        steps: [
            "Look in the browser's menu for **Install** or **Add to Home screen**.",
            'No such option means this browser cannot install web apps. Chrome, Edge, and Safari can.',
        ],
        note: '',
    };
}

// One step as text and bold parts, in order: [{ text, bold }].
export function stepParts(step) {
    return String(step).split('**').map((text, index) => ({ text, bold: index % 2 === 1 })).filter((part) => part.text);
}
