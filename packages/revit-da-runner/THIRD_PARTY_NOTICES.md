# Third-Party Software Notices (`revit-da-runner` / `OmniScript.bundle.zip`)

The `revit-da-runner` distribution includes `revit_da_runner/data/OmniScript.bundle.zip` (deployed to Autodesk Platform Services Design Automation for Revit as the `OmniScript` AppBundle). In addition to `OmniScript.dll` (MIT License, Copyright (c) 2026 Jonas Hoyer), `OmniScript.bundle.zip` redistributes the following third-party binary components:

| Archive Path | Component & Version | License |
| :--- | :--- | :--- |
| `OmniScript.bundle/Contents/python/*` | CPython `3.12.9` Windows x64 Embeddable Package (including OpenSSL 3.x, libffi, SQLite, zlib, Unicode data, and VC++ runtime redistributables) | PSF License Version 2 & component notices (full file preserved at `OmniScript.bundle/Contents/python/LICENSE.txt`) |
| `OmniScript.bundle/Contents/Python.Runtime.dll` | `pythonnet` `3.1.0` | MIT License |
| `OmniScript.bundle/Contents/Newtonsoft.Json.dll` | `Newtonsoft.Json` `13.0.3` | MIT License |
| `OmniScript.bundle/Contents/System.Reflection.Metadata.dll` | Microsoft `System.Reflection.Metadata` `10.0.2` | MIT License |
| `OmniScript.bundle/Contents/System.Collections.Immutable.dll` | Microsoft `System.Collections.Immutable` `10.0.2` | MIT License |
| `OmniScript.bundle/Contents/DesignAutomationBridge.dll` | `Autodesk.Forge.DesignAutomation.Revit` `2026.0.0` | Autodesk Web Services API Terms of Service & Amendment (unmodified inclusion in Design Automation AppBundle) |

---

## 1. CPython 3.12.9 (`OmniScript.bundle/Contents/python/`)

Copyright (c) 2001-2025 Python Software Foundation; All Rights Reserved.

The complete Python Software Foundation License Version 2 and all bundled CPython third-party library notices (OpenSSL Apache-2.0, libffi MIT, SQLite Public Domain, bzip2, lzma, expat, zlib, and Unicode data) are shipped verbatim inside the AppBundle at `OmniScript.bundle/Contents/python/LICENSE.txt`.

1. This LICENSE AGREEMENT is between the Python Software Foundation ("PSF"), and the Individual or Organization ("Licensee") accessing and otherwise using Python 3.12.9 software in source or binary form and its associated documentation.
2. Subject to the terms and conditions of this License Agreement, PSF hereby grants Licensee a nonexclusive, royalty-free, world-wide license to reproduce, analyze, test, perform and/or display publicly, prepare derivative works, distribute, and otherwise use Python 3.12.9 alone or in any derivative version, provided, however, that PSF's License Agreement and PSF's notice of copyright, i.e., "Copyright (c) 2001-2025 Python Software Foundation; All Rights Reserved" are retained in Python 3.12.9 alone or in any derivative version prepared by Licensee.
3. In the event Licensee prepares a derivative work that is based on or incorporates Python 3.12.9 or any part thereof, and wants to make the derivative work available to others as provided herein, then Licensee hereby agrees to include in any such work a brief summary of the changes made to Python 3.12.9. *(Note: `OmniScript` ships unmodified CPython 3.12.9 binaries and enables `Lib\site-packages` + `import site` in `python312._pth`.)*
4. PSF is making Python 3.12.9 available to Licensee on an "AS IS" basis. PSF MAKES NO REPRESENTATIONS OR WARRANTIES, EXPRESS OR IMPLIED. BY WAY OF EXAMPLE, BUT NOT LIMITATION, PSF MAKES NO AND DISCLAIMS ANY REPRESENTATION OR WARRANTY OF MERCHANTABILITY OR FITNESS FOR ANY PARTICULAR PURPOSE OR THAT THE USE OF PYTHON 3.12.9 WILL NOT INFRINGE ANY THIRD PARTY RIGHTS.
5. PSF SHALL NOT BE LIABLE TO LICENSEE OR ANY OTHER USERS OF PYTHON 3.12.9 FOR ANY INCIDENTAL, SPECIAL, OR CONSEQUENTIAL DAMAGES OR LOSS AS A RESULT OF MODIFYING, DISTRIBUTING, OR OTHERWISE USING PYTHON 3.12.9, OR ANY DERIVATIVE THEREOF, EVEN IF ADVISED OF THE POSSIBILITY THEREOF.
6. This License Agreement will automatically terminate upon a material breach of its terms and conditions.
7. Nothing in this License Agreement shall be deemed to create any relationship of agency, partnership, or joint venture between PSF and Licensee. This License Agreement does not grant permission to use PSF trademarks or trade name in a trademark sense to endorse or promote products or services of Licensee, or any third party.
8. By copying, installing or otherwise using Python 3.12.9, Licensee agrees to be bound by the terms and conditions of this License Agreement.

---

## 2. Python.NET (`pythonnet` 3.1.0 — `Python.Runtime.dll`)

MIT License

Copyright (c) 2006-2021 the contributors of the Python.NET project

Permission is hereby granted, free of charge, to any person obtaining a copy of this software and associated documentation files (the "Software"), to deal in the Software without restriction, including without limitation the rights to use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of the Software, and to permit persons to whom the Software is furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.

---

## 3. Json.NET (`Newtonsoft.Json` 13.0.3 — `Newtonsoft.Json.dll`)

The MIT License (MIT)

Copyright (c) 2007 James Newton-King

Permission is hereby granted, free of charge, to any person obtaining a copy of this software and associated documentation files (the "Software"), to deal in the Software without restriction, including without limitation the rights to use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of the Software, and to permit persons to whom the Software is furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.

---

## 4. Microsoft .NET Libraries (`System.Reflection.Metadata` 10.0.2 & `System.Collections.Immutable` 10.0.2)

The MIT License (MIT)

Copyright (c) .NET Foundation and Contributors
© Microsoft Corporation. All rights reserved.

Permission is hereby granted, free of charge, to any person obtaining a copy of this software and associated documentation files (the "Software"), to deal in the Software without restriction, including without limitation the rights to use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of the Software, and to permit persons to whom the Software is furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.

*(Additional third-party component attributions for .NET runtime libraries—including Unicode data and zlib-ng—apply as published in Microsoft's NuGet `THIRD-PARTY-NOTICES.TXT`.)*

---

## 5. Autodesk Design Automation Bridge (`Autodesk.Forge.DesignAutomation.Revit` 2026.0.0 — `DesignAutomationBridge.dll`)

**Basis for Inclusion:** `DesignAutomationBridge.dll` is distributed unmodified inside `OmniScript.bundle.zip` solely as part of the `OmniScript` Design Automation for Revit application package, as permitted for "Autodesk Content" packaged within an application targeting the Autodesk Platform Services Design Automation API under the Autodesk Web Services API Terms of Service and its NuGet `LICENSE.txt` amendment below.

```text
AMENDMENT TO TERMS OF SERVICE
ABOUT BOX
---------------------------------
AMENDMENT TO TERMS OF SERVICE:
This piece of software is "Autodesk Content" as defined in and governed under the Autodesk Web Service API Terms of Service located at https://www.autodesk.com/company/legal-notices-trademarks/terms-of-service-autodesk360-web-services/forge-platform-web-services-api-terms-of-service with the following modification: The grant to prepare derivative works of such Autodesk Content solely within Your Application does not include the right to modify such Autodesk Content.
----------------------------------
ABOUT BOX:
DesignAutomationBridge (c) 2019 Autodesk, Inc. All rights reserved.
All use of this Software is subject to the terms and conditions of the Web Services API Terms of Service (located here: https://www.autodesk.com/company/legal-notices-trademarks/terms-of-service-autodesk360-web-services/forge-platform-web-services-api-terms-of-service ) accepted upon installation of this Software and/or packaged or referenced with the Software.
Privacy
To learn more about Autodesk's online and offline privacy practices, please see the Autodesk Privacy Statement: https://www.autodesk.com/company/legal-notices-trademarks/privacy-statement
Autodesk Trademarks
The trademarks on the Autodesk Trademarks page (https://www.autodesk.com/company/legal-notices-trademarks/trademarks/autodesk-inc) are registered trademarks or trademarks of Autodesk, Inc., and/or its subsidiaries and/or affiliates in the USA and/or other countries.
All other brand names, product names or trademarks belong to their respective holders.
Patents
This Product or Service is protected by patents listed on the Autodesk Patents page: https://www.autodesk.com/company/legal-notices-trademarks/patents
Autodesk Cloud and Desktop Components
This Product or Service may incorporate or use background Autodesk online and desktop technology components. For information about these components, see Autodesk Cloud Platform Components (https://www.autodesk.com/company/legal-notices-trademarks/autodesk-cloud-platform-components and Autodesk Desktop Platform Components (https://www.autodesk.com/company/legal-notices-trademarks/autodesk-desktop-platform-components ).
```
