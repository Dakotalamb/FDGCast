// Test-only module. Captures the actual Windows desktop, including OBS's D3D display.
#include <obs-module.h>
#include <obs-frontend-api.h>
#include <QApplication>
#include <QDialog>
#include <QDockWidget>
#include <QEventLoop>
#include <QFile>
#include <QJsonDocument>
#include <QJsonObject>
#include <QPlatformSurfaceEvent>
#include <QScreen>
#include <QTimer>
#include <QWindow>
#include <stdexcept>
#include "classic-preview.hpp"
OBS_DECLARE_MODULE()
MODULE_EXPORT const char *obs_module_description(void){return "FDGCast preview pixel regression (test only)";}
static void require(bool ok,const char *message){if(!ok)throw std::runtime_error(message);}
static void settle(){QEventLoop loop;QTimer::singleShot(650,&loop,&QEventLoop::quit);loop.exec();}
struct SurfaceWatch : QObject {
    int destroyed=0;
    bool eventFilter(QObject *,QEvent *event) override {
        if(event->type()==QEvent::PlatformSurface && static_cast<QPlatformSurfaceEvent *>(event)->surfaceEventType()==QPlatformSurfaceEvent::SurfaceAboutToBeDestroyed)++destroyed;
        return false;
    }
};
static QJsonObject result;
static QString outputPath;
static void verifyPixel(QWidget *preview,const QString &stage)
{
    settle();
    require(preview->isVisible(),"Preview hidden during pixel check");
    const auto point=preview->mapToGlobal(preview->rect().center());
    auto *screen=preview->screen();
    auto shot=screen->grabWindow(0);
    require(!shot.isNull(),"Windows desktop capture unavailable");
    shot.save(outputPath+"-"+stage+".png");
    require(screen->geometry().contains(point),"Preview pixel fell outside the test desktop");
    auto sample=screen->grabWindow(0,point.x(),point.y(),1,1).toImage();
    require(!sample.isNull(),"Preview pixel capture unavailable");
    auto color=sample.pixelColor(0,0);
    result[stage]=QJsonObject{{"red",color.red()},{"green",color.green()},{"blue",color.blue()}};
    require(color.red()>190 && color.green()<80 && color.blue()<80,"Preview no longer renders the solid red test scene");
}
static void verify()
{
    outputPath=qEnvironmentVariable("FDGCAST_PREVIEW_QA_REPORT");
    QPointer<ClassicPreviewDock> host;
    try {
        auto *window=static_cast<QMainWindow *>(obs_frontend_get_main_window());
        window->showNormal();
        // Keep every sampled viewport on the runner's small virtual screen.
        // Otherwise docking beside the standard panels can push its center
        // outside the desktop and a screen grab falsely returns black.
        for(auto *dock:window->findChildren<QDockWidget *>())dock->hide();
        auto area=window->screen()->availableGeometry().adjusted(20,20,-20,-20);
        window->setGeometry(area);window->raise();window->activateWindow();
        auto *original=window->centralWidget();auto *preview=original->findChild<QWidget *>("preview");
        require(preview,"Original preview missing");
        obs_video_info video{};require(obs_get_video_info(&video),"Missing main video");
        auto *scene=obs_scene_create("Preview red fixture");
        auto *settings=obs_data_create();obs_data_set_int(settings,"color",0xff0000ff);
        obs_data_set_int(settings,"width",video.base_width);obs_data_set_int(settings,"height",video.base_height);
        auto *color=obs_source_create("color_source_v3","Preview red",settings,nullptr);obs_data_release(settings);
        require(color,"Color fixture unavailable");obs_scene_add(scene,color);obs_source_release(color);
        obs_frontend_set_current_scene(obs_scene_get_source(scene));obs_frontend_set_preview_enabled(true);obs_scene_release(scene);
        verifyPixel(preview,"baseline");
        SurfaceWatch watch;preview->windowHandle()->installEventFilter(&watch);
        for(int cycle=0;cycle<3;++cycle){
            host=new ClassicPreviewDock(window,"fdgcast-preview-qa");
            require(obs_frontend_add_custom_qdock("fdgcast-preview-qa",host),"Dock registration failed");
            require(host->attach(),"Attach failed");
            auto *dock=host.data();
            dock->show();
            verifyPixel(preview,QString("initial-docked-%1").arg(cycle));
            dock->setFloating(true);dock->resize(720,480);dock->move(40,40);dock->raise();
            verifyPixel(preview,QString("floating-%1").arg(cycle));
            dock->setFloating(false);window->raise();
            verifyPixel(preview,QString("docked-%1").arg(cycle));
            obs_frontend_set_preview_program_mode(true);
            verifyPixel(preview,QString("studio-%1").arg(cycle));
            obs_frontend_set_preview_program_mode(false);
            host->restore();require(window->centralWidget()==original,"Editor restoration failed");
            obs_frontend_remove_dock("fdgcast-preview-qa");if(host)delete host.data();host.clear();
            verifyPixel(preview,QString("restored-%1").arg(cycle));
        }
        result["destroyed_surfaces"]=watch.destroyed;
        require(watch.destroyed==0,"Moving the editor destroyed its native rendering surface");
        result["success"]=true;
    } catch(const std::exception &e){result["success"]=false;result["error"]=QString::fromUtf8(e.what());}
    if(host){host->restore();obs_frontend_remove_dock("fdgcast-preview-qa");if(host)delete host.data();}
    QFile output(outputPath);if(output.open(QIODevice::WriteOnly))output.write(QJsonDocument(result).toJson());
    QTimer::singleShot(500,qApp,[]{
        for(auto *w:qApp->topLevelWidgets())if(auto *dialog=qobject_cast<QDialog *>(w))dialog->reject();
        static_cast<QWidget *>(obs_frontend_get_main_window())->close();
    });
}
static void event(enum obs_frontend_event value,void *){if(value==OBS_FRONTEND_EVENT_FINISHED_LOADING)QTimer::singleShot(1500,qApp,verify);}
bool obs_module_load(void){return true;}
void obs_module_post_load(void){obs_frontend_add_event_callback(event,nullptr);}
void obs_module_unload(void){obs_frontend_remove_event_callback(event,nullptr);}
