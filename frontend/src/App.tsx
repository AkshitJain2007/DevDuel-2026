import { Navigate, Route, Routes } from 'react-router-dom';
import Onboarding1 from './pages/onboarding-1';
import Onboarding21 from './pages/onboarding-2.1';
import Onboarding22 from './pages/onboarding-2.2';
import Pickr1 from './pages/Pickr-1';
import Home from './pages/Home';
import Pingr1 from './pages/Pingr-1';
import Pingr2 from './pages/Pingr-2';

export default function App() {
  return (
    <Routes>
      <Route path="/" element={<Navigate to="/onboarding-1" replace />} />
      <Route path="/onboarding-1" element={<Onboarding1 />} />
      <Route path="/onboarding-2.1" element={<Onboarding21 />} />
      <Route path="/onboarding-2.2" element={<Onboarding22 />} />
      <Route path="/Pickr-1" element={<Pickr1 />} />
      <Route path="/home" element={<Home />} />
      <Route path="/Pingr-1" element={<Pingr1 />} />
      <Route path="/Pingr-2" element={<Pingr2 />} />
      <Route path="*" element={<Navigate to="/onboarding-1" replace />} />
    </Routes>
  );
}
